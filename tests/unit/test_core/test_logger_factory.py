"""Unit tests for LoggerFactory - centralized logging configuration system.

This module tests all aspects of the LoggerFactory including initialization,
logger creation, format consistency, handlers and thread safety.
"""

import gc
import io
import logging
import os
import pickle
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from panther.cli.core.base import setup_logging
from panther.core.utils.feature_registry import (
    feature_registry,
    register_module_feature,
)
from panther.core.utils.logger_factory import TRACE, LoggerFactory


class RecordList(logging.Handler):
    """Keep every record a logger passes, at any level, and its message."""

    def __init__(self):
        super().__init__(logging.NOTSET)
        self.records = []
        self.messages = []

    def emit(self, record):
        self.records.append(record)
        self.messages.append(record.getMessage())


def file_handlers(logger):
    """Return a logger's file handlers."""
    return [h for h in logger.handlers if isinstance(h, logging.FileHandler)]


def close_handlers_under(folder, *loggers):
    """Close the given loggers' handlers and every file handler under folder.

    Args:
        folder: The folder whose log files every logger stops writing.
        *loggers: Loggers that lose all their handlers.
    """
    for logger in loggers:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
    every_logger = [logging.root] + [
        logger
        for logger in list(logging.Logger.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
    ]
    for logger in every_logger:
        for handler in file_handlers(logger):
            if Path(handler.baseFilename).is_relative_to(folder):
                logger.removeHandler(handler)
                handler.close()


def shared_handlers(logger):
    """Return a logger's handlers that every logger shares: the statistics one."""
    return [h for h in logger.handlers if getattr(h, "_panther_shared", False)]


def console_handlers(logger):
    """Return a logger's console handlers."""
    return [
        h
        for h in logger.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]


def console_levels(logger):
    """Return the levels of a logger's console handlers."""
    return [h.level for h in console_handlers(logger)]


def configuration_the_factory_keeps():
    """Initialize the factory; return the dictionary it keeps its configuration in.

    The factory keeps a first configuration that names no log file as it is, so
    the dictionary also shows what later calls store.
    """
    configuration = {"enable_colors": False}
    LoggerFactory.initialize(configuration)
    return configuration


@pytest.fixture
def root_warnings():
    """Collect the root logger's records at WARNING and above during the test."""
    records = RecordList()
    records.setLevel(logging.WARNING)
    logging.getLogger().addHandler(records)
    yield records
    logging.getLogger().removeHandler(records)


def unfeatured_name(prefix):
    """Return a fresh logger name that the feature registry gives no feature."""
    name = f"{prefix}_{uuid.uuid4().hex}"
    assert feature_registry.detect_feature(name) is None
    return name


@pytest.fixture
def kept_levels():
    """Give every logger and handler back the level it had before the test.

    A level change re-levels the console of every logger the factory made in
    the process, those of other tests included.
    """
    loggers = [logging.getLogger()] + [
        logger
        for logger in list(logging.Logger.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
    ]
    levels = {}
    for logger in loggers:
        levels[logger] = logger.level
        for handler in logger.handlers:
            levels[handler] = handler.level
    yield
    for target, level in levels.items():
        target.setLevel(level)


def initialize_with_entries(feature_levels):
    """Bring new feature entries with a later configuration, at the same level."""
    LoggerFactory.initialize({"feature_levels": feature_levels})


#: Three pairs of threads that each could wait for the other for good.
LOCKS_SCRIPT = """
import faulthandler
import logging
import os
import pathlib
import threading

from panther.core.utils.logger_factory import LoggerFactory

# Instead of hanging, say where each thread waits
faulthandler.dump_traceback_later(200, exit=True)
folder = pathlib.Path({folder!r})
LoggerFactory.initialize(
    {{
        "level": "DEBUG",
        "enable_colors": False,
        "output_file": str(folder / "run.log"),
    }}
)
# Such a name logs how its level was chosen
names = iter(["docker_builder", "docker_registry"])


def run_beside(first, name, then):
    '''Do first, start a thread that makes a logger, and do then.'''
    first()
    maker = threading.Thread(target=logging.getLogger, args=(name,), daemon=True)
    maker.start()
    # Let it come as far as it can
    maker.join(timeout=1)
    then()
    maker.join(timeout=60)
    print("waits" if maker.is_alive() else "made", name, flush=True)


# logging.config: logging's lock, then a logger
def ask_and_release():
    logging.getLogger("asked_under_the_lock")
    logging._lock.release()


run_beside(logging._lock.acquire, next(names), ask_and_release)

# A file that closes: the handler's lock, then logging's
[file_handler] = [
    handler
    for handler in logging.root.handlers
    if isinstance(handler, logging.FileHandler)
]


def close_and_release():
    file_handler.close()
    file_handler.release()


run_beside(file_handler.acquire, next(names), close_and_release)

# Everything at once
def repeat(work):
    for number in range(150):
        work(number)


def ask_under_the_lock(number):
    with logging._lock:
        logging.getLogger(f"under_the_lock_{{number}}")


def change_the_levels(number):
    LoggerFactory.initialize(
        {{
            "enable_colors": False,
            "level": ["DEBUG", "INFO"][number % 2],
            "feature_levels": {{"docker_operations": ["DEBUG", "ERROR"][number % 2]}},
        }}
    )


works = [
    lambda number: logging.getLogger(f"docker_probe_{{number}}").debug("a line"),
    lambda number: logging.getLogger(f"docker_probe_{{number}}").debug("a line"),
    ask_under_the_lock,
    change_the_levels,
    lambda number: LoggerFactory.close_log_files(folder),
]
threads = [threading.Thread(target=repeat, args=(w,), daemon=True) for w in works]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join(timeout=100)
if not any(thread.is_alive() for thread in threads):
    print("no thread waits", flush=True)
# Without logging's last steps, which would wait for a lock that is never let go
os._exit(0)
"""

#: The two ways new feature entries reach the loggers already made.
LEVEL_WALKS = [
    pytest.param(LoggerFactory.update_all_feature_levels, id="update"),
    pytest.param(initialize_with_entries, id="initialize"),
]


class OtherThread:
    """Make a logger in another thread and stop it part-way.

    ``meanwhile`` waits until the thread has reached ``pause``, does the change,
    and joins the thread. A thread that holds a lock the change needs goes on
    by itself after a moment, so the change comes after it.
    """

    def __init__(self, make):
        self.result = None
        self._make = make
        self._reached = threading.Event()
        self._changed = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        self.result = self._make()

    def pause(self):
        """Stop here, once, when the other thread is the caller."""
        if threading.current_thread() is self._thread and not self._reached.is_set():
            self._reached.set()
            self._changed.wait(timeout=1)

    def meanwhile(self, change):
        """Do ``change`` while the thread is stopped; return the logger it made."""
        self._thread.start()
        assert self._reached.wait(timeout=60)
        change()
        self._changed.set()
        self._thread.join(timeout=60)
        assert not self._thread.is_alive()
        return self.result


class TestLoggerFactory:
    """Test LoggerFactory functionality."""

    @pytest.fixture(autouse=True)
    def reset_factory(self):
        """Reset LoggerFactory state before each test.

        The root logger's handlers and level go back too: the factory's cache
        names the root's console, so a later test (or a level sweep) that
        reaches the root through the cache must find that console on the root.
        """
        # Store original state
        original_initialized = LoggerFactory._initialized
        original_root_configured = LoggerFactory._root_logger_configured
        original_config = LoggerFactory._config.copy()
        original_handlers = LoggerFactory._handler_cache.copy()
        original_feature_levels = LoggerFactory._feature_levels.copy()
        root_logger = logging.getLogger()
        original_root_handlers = root_logger.handlers[:]
        original_root_level = root_logger.level

        # Reset state
        LoggerFactory._initialized = False
        LoggerFactory._root_logger_configured = False
        LoggerFactory._config = {}
        LoggerFactory._handler_cache = {}

        # Clear root logger handlers
        for handler in root_logger.handlers[:]:
            root_logger.removeHandler(handler)

        yield

        # Restore original state
        LoggerFactory._initialized = original_initialized
        LoggerFactory._root_logger_configured = original_root_configured
        LoggerFactory._config = original_config
        LoggerFactory._handler_cache = original_handlers
        LoggerFactory._feature_levels = original_feature_levels
        for handler in root_logger.handlers[:]:
            root_logger.removeHandler(handler)
        for handler in original_root_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(original_root_level)

    def test_initialize_default_config(self):
        """Test initialization with default configuration."""
        config = {
            "level": "INFO",
            "format": "%(asctime)s [%(levelname)s] - %(module)s - %(message)s",
        }
        LoggerFactory.initialize(config)

        assert LoggerFactory._initialized
        assert LoggerFactory._config == config
        assert LoggerFactory._root_logger_configured

    def test_initialize_only_once(self):
        """Test that factory can only be initialized once."""
        config1 = {"level": "INFO", "format": "%(levelname)s - %(message)s"}
        config2 = {"level": "DEBUG", "format": "%(asctime)s - %(message)s"}

        LoggerFactory.initialize(config1)
        LoggerFactory.initialize(config2)  # Should not change config

        assert LoggerFactory._config == config1

    def test_get_logger_auto_initialize(self):
        """Test that get_logger auto-initializes with defaults if needed."""
        logger = LoggerFactory.get_logger("test_logger")

        assert LoggerFactory._initialized
        assert logger is not None
        assert logger.name == "test_logger"
        # Auto-init uses ERROR as default level for early loggers
        assert LoggerFactory._config["level"] == "ERROR"

    def test_get_logger_creates_consistent_format(self):
        """Test that all loggers use consistent format."""
        config = {
            "level": "DEBUG",
            "format": "%(asctime)s [%(levelname)s] - %(name)s - %(message)s",
        }
        LoggerFactory.initialize(config)

        # Create multiple loggers
        logger1 = LoggerFactory.get_logger("logger1")
        logger2 = LoggerFactory.get_logger("logger2")
        logger3 = LoggerFactory.get_logger("module.submodule")

        # All should have same effective level (set to DEBUG for file capture)
        assert logger1.getEffectiveLevel() == logging.DEBUG
        assert logger2.getEffectiveLevel() == logging.DEBUG
        assert logger3.getEffectiveLevel() == logging.DEBUG

        # LoggerFactory creates loggers with propagate=False and their own handlers
        assert not logger1.propagate
        assert not logger2.propagate
        assert not logger3.propagate

        # Each logger should have at least one handler (console)
        assert len(logger1.handlers) >= 1
        assert len(logger2.handlers) >= 1
        assert len(logger3.handlers) >= 1

    def test_logger_caching(self):
        """Test that loggers are properly cached."""
        LoggerFactory.initialize({"level": "INFO"})

        logger1 = LoggerFactory.get_logger("cached_logger")
        logger2 = LoggerFactory.get_logger("cached_logger")

        # Should return the same logger instance
        assert logger1 is logger2

    def test_color_formatter_with_colorlog(self):
        """Test color formatter when colorlog is available."""
        import sys

        mock_colorlog = MagicMock()
        mock_formatter = MagicMock()
        mock_colorlog.ColoredFormatter.return_value = mock_formatter

        # colorlog is imported inside _create_formatter via contextlib.suppress
        # so we need to patch it in sys.modules
        with patch.dict(sys.modules, {"colorlog": mock_colorlog}):
            config = {"level": "INFO", "format": "%(message)s", "enable_colors": True}
            LoggerFactory.initialize(config)

            # Should have tried to create ColoredFormatter
            mock_colorlog.ColoredFormatter.assert_called_once()

    def test_fallback_formatter_without_colorlog(self):
        """Test fallback to regular formatter when colorlog unavailable."""
        import sys

        # Remove colorlog from sys.modules to simulate it not being installed
        saved = sys.modules.get("colorlog")
        sys.modules["colorlog"] = None  # type: ignore[assignment]
        try:
            config = {"level": "INFO", "format": "%(message)s", "enable_colors": True}
            LoggerFactory.initialize(config)

            # Should still work with regular formatter
            formatter = LoggerFactory._create_formatter()
            assert isinstance(formatter, logging.Formatter)
        finally:
            if saved is not None:
                sys.modules["colorlog"] = saved
            elif "colorlog" in sys.modules:
                del sys.modules["colorlog"]

    def test_handler_deduplication(self):
        """Test that handlers are not duplicated."""
        LoggerFactory.initialize({"level": "INFO"})

        # Force recreation of handlers
        LoggerFactory._setup_root_logger()
        LoggerFactory._setup_root_logger()

        # Should still have only one console handler
        root_logger = logging.getLogger()
        console_handlers = [
            h for h in root_logger.handlers if isinstance(h, logging.StreamHandler)
        ]
        assert len(console_handlers) == 1

    def test_thread_safety(self):
        """Test LoggerFactory is thread-safe."""
        config = {
            "level": "INFO",
            "format": "%(asctime)s [%(levelname)s] - %(name)s - %(message)s",
        }

        results = []
        errors = []

        def worker(worker_id):
            try:
                # Try to initialize (only first should succeed)
                LoggerFactory.initialize(config)

                # Create logger
                logger = LoggerFactory.get_logger(f"worker_{worker_id}")

                # Use logger
                logger.info(f"Message from worker {worker_id}")

                results.append(
                    {
                        "worker_id": worker_id,
                        "logger_name": logger.name,
                        "initialized": LoggerFactory._initialized,
                    }
                )
            except Exception as e:
                errors.append((worker_id, str(e)))

        # Run multiple threads
        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(worker, i) for i in range(10)]
            for future in as_completed(futures):
                future.result()

        # All should succeed
        assert len(errors) == 0
        assert len(results) == 10

        # All should see initialized state
        assert all(r["initialized"] for r in results)

        # All should have unique logger names
        logger_names = [r["logger_name"] for r in results]
        assert len(set(logger_names)) == 10

    def test_concurrent_logger_creation(self):
        """Test concurrent logger creation doesn't cause issues."""
        LoggerFactory.initialize({"level": "INFO"})

        loggers = []
        lock = threading.Lock()

        def create_logger(name):
            logger = LoggerFactory.get_logger(name)
            with lock:
                loggers.append(logger)

        threads = []
        for i in range(20):
            thread = threading.Thread(target=create_logger, args=(f"logger_{i}",))
            threads.append(thread)
            thread.start()

        for thread in threads:
            thread.join()

        # All loggers should be created
        assert len(loggers) == 20

        # All should have unique names
        names = [logger.name for logger in loggers]
        assert len(set(names)) == 20

    def test_output_file_in_config(self):
        """Test output file configuration."""
        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = Path(tmpdir) / "configured.log"

            config = {
                "level": "INFO",
                "format": "%(levelname)s - %(message)s",
                "output_file": str(log_file),
            }
            LoggerFactory.initialize(config)

            logger = LoggerFactory.get_logger("file_config_test")
            logger.info("Configured file test")

            # Force flush
            for handler in logging.getLogger().handlers:
                if hasattr(handler, "flush"):
                    handler.flush()

            assert log_file.exists()
            assert "Configured file test" in log_file.read_text()

    def test_logging_levels(self):
        """Test all logging levels work correctly."""
        LoggerFactory.initialize({"level": "DEBUG"})

        logger = LoggerFactory.get_logger("level_test")

        # All these should work without error
        logger.debug("Debug message")
        logger.info("Info message")
        logger.warning("Warning message")
        logger.error("Error message")
        logger.critical("Critical message")

    def test_custom_format_string(self):
        """Test custom format strings."""
        custom_format = "%(name)s | %(levelname)s | %(message)s"
        LoggerFactory.initialize({"level": "INFO", "format": custom_format})

        # Capture log output
        with patch("sys.stdout", new_callable=MagicMock) as mock_stdout:
            logger = LoggerFactory.get_logger("format_test")
            logger.info("Test message")

            # Get what was written
            write_calls = mock_stdout.write.call_args_list
            output = "".join(call[0][0] for call in write_calls if call[0])

            # Should contain our format elements
            assert "format_test" in output
            assert "INFO" in output
            assert "Test message" in output

    def test_get_logger_with_dots(self):
        """Test logger names with dots (module paths)."""
        LoggerFactory.initialize({"level": "INFO"})

        logger = LoggerFactory.get_logger("panther.core.utils.test")
        assert logger.name == "panther.core.utils.test"

        # Parent loggers should exist
        parent = logging.getLogger("panther.core.utils")
        assert parent is not None

    def test_formatter_with_exception(self):
        """Test that formatter handles exceptions properly."""
        LoggerFactory.initialize({"level": "INFO"})

        logger = LoggerFactory.get_logger("exception_test")

        try:
            raise ValueError("Test exception")
        except ValueError:
            # Should not raise error
            logger.exception("An error occurred")

    def test_a_trace_feature_logger_passes_trace_records(self, tmp_path):
        """A TRACE feature gates a new logger and its log file at TRACE.

        The logger is asked for once, as a single-instance class or a plain
        ``logging.getLogger`` asks, so only the new logger's own levels can
        let the record through.
        """
        LoggerFactory.initialize(
            {
                "level": "INFO",
                "output_file": str(tmp_path / "trace.log"),
                "feature_levels": {"trace_probe": "TRACE"},
            }
        )
        name = f"trace_probe_passed_{uuid.uuid4().hex}"
        logger = LoggerFactory.get_feature_logger(name, "trace_probe")
        try:
            records = RecordList()
            logger.addHandler(records)

            logger.trace("trace probe line")

            assert records.messages == ["trace probe line"]
            assert [h.level for h in file_handlers(logger)] == [TRACE]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_trace_record_names_the_code_that_logged_it(self):
        """A TRACE record names its caller's module and function, as INFO's does.

        A wrapper that passes a stacklevel of its own has its caller named.
        """
        LoggerFactory.initialize({"level": "TRACE", "enable_colors": False})
        logger = LoggerFactory.get_logger(unfeatured_name("trace_caller_probe"))
        records = RecordList()
        logger.addHandler(records)

        def log_for_my_caller(log):
            log("wrapped line", stacklevel=2)

        logger.info("line %d", 1)
        logger.trace("line %d", 1)
        log_for_my_caller(logger.info)
        log_for_my_caller(logger.trace)

        here = (
            Path(__file__).stem,
            "test_a_trace_record_names_the_code_that_logged_it",
        )
        assert [record.levelno for record in records.records] == [
            logging.INFO,
            TRACE,
            logging.INFO,
            TRACE,
        ]
        assert [(record.module, record.funcName) for record in records.records] == (
            [here] * 4
        )
        assert records.messages == ["line 1", "line 1", "wrapped line", "wrapped line"]

    def test_a_second_request_with_a_trace_feature_passes_trace_records(self, tmp_path):
        """A second request with a feature set to TRACE lowers logger and file.

        The first request names no feature, so the logger is made at the entry of
        the feature the registry gives its name; no level changes between the
        two, so only the second request can lower the logger and its log file.
        """
        name = f"trace_probe_asked_again_{uuid.uuid4().hex}"
        register_module_feature(name, "calm_probe")
        LoggerFactory.initialize(
            {
                "level": "INFO",
                "output_file": str(tmp_path / "trace.log"),
                "feature_levels": {"calm_probe": "INFO", "trace_probe": "TRACE"},
            }
        )
        logger = logging.getLogger(name)
        try:
            assert logger.level == logging.DEBUG
            assert [h.level for h in file_handlers(logger)] == [logging.DEBUG]

            assert LoggerFactory.get_feature_logger(name, "trace_probe") is logger
            records = RecordList()
            logger.addHandler(records)

            logger.trace("trace probe line")

            assert records.messages == ["trace probe line"]
            assert [h.level for h in file_handlers(logger)] == [TRACE]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_feature_moved_to_trace_and_back_moves_the_gate_across_debug(
        self, tmp_path
    ):
        """Re-levelling takes TRACE to the logger and its file, and undoes it."""
        name = f"trace_probe_detected_{uuid.uuid4().hex}"
        register_module_feature(name, "trace_probe")
        LoggerFactory.initialize(
            {"level": "INFO", "output_file": str(tmp_path / "trace.log")}
        )
        logger = LoggerFactory.get_logger(name)
        try:
            [file_handler] = file_handlers(logger)
            records = RecordList()
            logger.addHandler(records)

            LoggerFactory.update_all_feature_levels({"trace_probe": "TRACE"})
            logger.trace("trace probe line")

            assert records.messages == ["trace probe line"]
            assert (logger.level, file_handler.level) == (TRACE, TRACE)

            LoggerFactory.update_all_feature_levels({"trace_probe": "INFO"})

            assert (logger.level, file_handler.level) == (
                logging.DEBUG,
                logging.DEBUG,
            )
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_trace_round_trip_gives_an_owners_levels_back(self, tmp_path):
        """A move to TRACE and back puts an owner's levels back, not DEBUG.

        The owner set the logger to INFO, and its log file was left at
        WARNING; both take TRACE, then get those levels back.
        """
        name = f"trace_probe_round_trip_{uuid.uuid4().hex}"
        register_module_feature(name, "trace_probe")
        LoggerFactory.initialize(
            {"level": "INFO", "output_file": str(tmp_path / "trace.log")}
        )
        logger = LoggerFactory.get_logger(name)
        try:
            [file_handler] = file_handlers(logger)
            logger.setLevel(logging.INFO)
            file_handler.setLevel(logging.WARNING)

            LoggerFactory.update_all_feature_levels({"trace_probe": "TRACE"})

            assert (logger.level, file_handler.level) == (TRACE, TRACE)

            LoggerFactory.update_all_feature_levels({"trace_probe": "INFO"})

            assert (logger.level, file_handler.level) == (
                logging.INFO,
                logging.WARNING,
            )
        finally:
            close_handlers_under(tmp_path, logger)

    def test_after_a_round_trip_an_owners_own_trace_still_goes_to_debug(self, tmp_path):
        """The level a round trip kept does not outlive it."""
        name = f"trace_probe_kept_once_{uuid.uuid4().hex}"
        register_module_feature(name, "trace_probe")
        LoggerFactory.initialize({"level": "INFO"})
        logger = LoggerFactory.get_logger(name)
        logger.setLevel(logging.INFO)
        try:
            LoggerFactory.update_all_feature_levels({"trace_probe": "TRACE"})
            LoggerFactory.update_all_feature_levels({"trace_probe": "INFO"})
            # As an owner that sets TRACE on its own logger
            logger.setLevel(TRACE)

            LoggerFactory.update_all_feature_levels({"trace_probe": "INFO"})

            assert logger.level == logging.DEBUG
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_level_above_trace_keeps_the_level_a_loggers_owner_set(self, tmp_path):
        """An observer's or a test case's own logger level stays above TRACE.

        This case pins earlier behaviour: it held before loggers took TRACE,
        and it fails if a re-level at a level above TRACE opens such a logger
        to DEBUG.
        """
        name = f"trace_probe_owned_{uuid.uuid4().hex}"
        register_module_feature(name, "trace_probe")
        LoggerFactory.initialize({"level": "INFO"})
        logger = LoggerFactory.get_logger(name)
        # As an observer's or a test case's logging setup sets its own logger
        logger.setLevel(logging.INFO)
        try:
            LoggerFactory.update_all_feature_levels({"trace_probe": "WARNING"})

            assert LoggerFactory.get_feature_logger(name, "trace_probe") is logger
            assert logger.level == logging.INFO
        finally:
            close_handlers_under(tmp_path, logger)

    def test_root_console_handler_survives_a_closed_stdout(
        self, kept_levels, capsys, monkeypatch
    ):
        """The root's console handler logs on today's stdout once its own is closed."""
        root = logging.getLogger()
        before = list(root.handlers)
        gone = io.StringIO()
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdout", gone)
            LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
        gone.close()
        capsys.readouterr()
        marker = f"root line after the stdout closed {uuid.uuid4().hex}"
        try:
            root.error(marker)

            captured = capsys.readouterr()
            assert "--- Logging error ---" not in captured.err
            assert captured.out.count(marker) == 1
        finally:
            for handler in list(root.handlers):
                if handler not in before:
                    root.removeHandler(handler)
                    handler.close()

    def test_a_root_console_made_with_no_stdout_logs_on_stdout_once_it_is_back(
        self, kept_levels, capsys, monkeypatch
    ):
        """The root's console handler made while stdout is None moves to it later.

        While there is no stdout its records go to stderr; the first one
        logged once stdout is back reaches stdout.
        """
        root = logging.getLogger()
        before = list(root.handlers)
        while_none = f"root line while there is no stdout {uuid.uuid4().hex}"
        marker = f"root line once stdout is back {uuid.uuid4().hex}"
        try:
            with monkeypatch.context() as patched:
                patched.setattr(sys, "stdout", None)
                LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
                root.error(while_none)
            root.error(marker)

            captured = capsys.readouterr()
            assert captured.err.count(while_none) == 1
            assert captured.out.count(marker) == 1
            assert marker not in captured.err
        finally:
            for handler in list(root.handlers):
                if handler not in before:
                    root.removeHandler(handler)
                    handler.close()

    def test_a_root_console_made_in_console_to_and_off_the_root_at_its_end_is_restored(
        self,
    ):
        """The root's handler, made in the block and taken off there, is on stdout."""
        root = logging.getLogger()
        with LoggerFactory.console_to(io.StringIO()):
            LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})
            (handler,) = console_handlers(root)
            root.removeHandler(handler)
        try:
            assert handler.stream is sys.stdout
        finally:
            handler.close()

    def test_a_new_level_reaches_an_earlier_loggers_console(self, kept_levels):
        """A logger made before a level change takes the new level on its console."""
        LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})
        logger = LoggerFactory.get_logger(unfeatured_name("relevel_probe_earlier"))

        LoggerFactory.initialize({"level": "INFO", "enable_colors": False})

        assert console_levels(logger) == [logging.INFO]

    def test_a_new_level_reaches_the_root_console(self, kept_levels):
        """The root logger's console handler takes the new level too."""
        LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})

        LoggerFactory.initialize({"level": "DEBUG", "enable_colors": False})

        assert console_levels(logging.getLogger()) == [logging.DEBUG]

    def test_a_level_change_leaves_a_feature_entrys_console(self, kept_levels):
        """A console set by a feature entry keeps that entry's level."""
        LoggerFactory.initialize(
            {
                "level": "ERROR",
                "enable_colors": False,
                "feature_levels": {"relevel_feature": "WARNING"},
            }
        )
        logger = LoggerFactory.get_logger(
            unfeatured_name("relevel_probe_featured"), "relevel_feature"
        )

        LoggerFactory.initialize({"level": "DEBUG", "enable_colors": False})

        assert console_levels(logger) == [logging.WARNING]

    def test_a_level_change_inside_quiet_console_waits_for_its_end(self, kept_levels):
        """Inside quiet_console the console stays at its floor, then takes the level."""
        LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})
        logger = LoggerFactory.get_logger(unfeatured_name("relevel_probe_quiet"))

        with LoggerFactory.quiet_console(logging.WARNING):
            LoggerFactory.initialize({"level": "DEBUG", "enable_colors": False})
            assert console_levels(logger) == [logging.WARNING]

        assert console_levels(logger) == [logging.DEBUG]

    def test_the_verbose_flag_reaches_a_logger_made_before_it(self, kept_levels):
        """``-v`` moves a logger made at the import-time ERROR level to INFO."""
        logger = LoggerFactory.get_logger(unfeatured_name("relevel_probe_import"))
        assert console_levels(logger) == [logging.ERROR]

        setup_logging(debug=False, verbose=True)

        assert console_levels(logger) == [logging.INFO]

    def test_a_dropped_feature_entry_hands_the_console_to_the_new_level(
        self, kept_levels
    ):
        """A console whose feature entry a later config drops takes the new level."""
        LoggerFactory.initialize(
            {
                "level": "ERROR",
                "enable_colors": False,
                "feature_levels": {"relevel_feature": "WARNING"},
            }
        )
        logger = LoggerFactory.get_logger(
            unfeatured_name("relevel_probe_dropped"), "relevel_feature"
        )
        assert console_levels(logger) == [logging.WARNING]

        LoggerFactory.initialize(
            {
                "level": "DEBUG",
                "enable_colors": False,
                "feature_levels": {"other_relevel_feature": "ERROR"},
            }
        )

        assert console_levels(logger) == [logging.DEBUG]

    def test_a_flag_level_outlasts_a_later_config_level(self, kept_levels):
        """After ``--debug``, a config's level leaves every console at DEBUG."""
        earlier = LoggerFactory.get_logger(unfeatured_name("relevel_probe_flag"))
        setup_logging(debug=True)

        LoggerFactory.initialize({"level": "INFO", "enable_colors": True})
        later = LoggerFactory.get_logger(unfeatured_name("relevel_probe_flag_later"))

        assert console_levels(earlier) == [logging.DEBUG]
        assert console_levels(later) == [logging.DEBUG]

    def test_without_a_flag_a_config_level_wins(self, kept_levels):
        """With no flag, a config's level replaces the CLI's default level."""
        earlier = LoggerFactory.get_logger(unfeatured_name("relevel_probe_noflag"))
        setup_logging()

        LoggerFactory.initialize({"level": "INFO", "enable_colors": True})

        assert console_levels(earlier) == [logging.INFO]

    def test_a_failed_file_move_puts_the_console_levels_back(
        self, kept_levels, tmp_path
    ):
        """When the new log file cannot be opened, the console keeps its level."""
        LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})
        logger = LoggerFactory.get_logger(unfeatured_name("relevel_probe_rollback"))

        with pytest.raises(OSError):
            LoggerFactory.initialize(
                {
                    "level": "DEBUG",
                    "enable_colors": False,
                    "output_file": str(tmp_path / "missing" / "run.log"),
                }
            )

        assert console_levels(logger) == [logging.ERROR]
        assert console_levels(logging.getLogger()) == [logging.ERROR]

    def test_without_debug_file_logging_a_moved_loggers_file_follows_it(
        self, kept_levels, tmp_path
    ):
        """With debug_file_logging off, the log file takes the new level too."""
        settings = {
            "enable_colors": False,
            "output_file": str(tmp_path / "run.log"),
            "debug_file_logging": False,
        }
        LoggerFactory.initialize({"level": "ERROR", **settings})
        logger = LoggerFactory.get_logger(unfeatured_name("relevel_probe_debug_off"))
        try:
            assert [h.level for h in file_handlers(logger)] == [logging.ERROR]

            LoggerFactory.initialize({"level": "DEBUG", **settings})

            assert [h.level for h in file_handlers(logger)] == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_library_loggers_file_takes_the_new_run_level(
        self, kept_levels, tmp_path
    ):
        """A library logger's log file stays at the run's level after a change."""
        settings = {"enable_colors": False, "output_file": str(tmp_path / "run.log")}
        LoggerFactory.initialize({"level": "INFO", **settings})
        # The name's first part is a loaded module outside panther
        logger = LoggerFactory.get_logger(unfeatured_name("logging.relevel_probe"))
        try:
            assert [h.level for h in file_handlers(logger)] == [logging.INFO]

            LoggerFactory.initialize({"level": "DEBUG", **settings})

            assert [h.level for h in file_handlers(logger)] == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_new_trace_level_opens_the_root_to_trace(self, kept_levels):
        """At TRACE the root logger and its console pass TRACE records."""
        LoggerFactory.initialize({"level": "INFO", "enable_colors": False})

        LoggerFactory.initialize({"level": "TRACE", "enable_colors": False})

        root = logging.getLogger()
        assert root.level == TRACE
        assert console_levels(root) == [TRACE]

    def test_a_new_trace_level_opens_an_earlier_logger_and_its_file(
        self, kept_levels, tmp_path
    ):
        """At TRACE an earlier logger and its log file pass TRACE records.

        debug_file_logging is on, so the file handler crosses DEBUG with the
        logger.
        """
        settings = {
            "enable_colors": False,
            "output_file": str(tmp_path / "run.log"),
            "debug_file_logging": True,
        }
        LoggerFactory.initialize({"level": "INFO", **settings})
        logger = LoggerFactory.get_logger(unfeatured_name("relevel_probe_trace"))
        try:
            LoggerFactory.initialize({"level": "TRACE", **settings})

            assert logger.level == TRACE
            assert console_levels(logger) == [TRACE]
            assert [h.level for h in file_handlers(logger)] == [TRACE]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_later_feature_with_an_entry_keeps_the_console_at_its_level(
        self, kept_levels
    ):
        """A logger asked for again with a feature that has an entry keeps it.

        It was made with a feature that has no entry; the later request's
        feature is the one a level change reads, so the change leaves its
        console at that feature's level.
        """
        LoggerFactory.initialize(
            {
                "level": "ERROR",
                "enable_colors": False,
                "feature_levels": {"relevel_second_feature": "WARNING"},
            }
        )
        name = unfeatured_name("relevel_probe_second_feature")
        logger = LoggerFactory.get_logger(name, "relevel_unset_feature")
        assert console_levels(logger) == [logging.ERROR]
        LoggerFactory.get_logger(name, "relevel_second_feature")

        LoggerFactory.initialize({"level": "DEBUG", "enable_colors": False})

        assert console_levels(logger) == [logging.WARNING]

    def test_a_trace_level_leaves_a_logger_its_owner_silenced(self, kept_levels):
        """A global TRACE level keeps a logger its owner raised above DEBUG there.

        Its console still takes the level; the logger's own level keeps its
        records out.
        """
        LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
        logger = LoggerFactory.get_logger(unfeatured_name("relevel_probe_silenced"))
        # As a tracker that silences its own logger
        logger.setLevel(logging.CRITICAL)

        LoggerFactory.initialize({"level": "TRACE", "enable_colors": False})

        assert logger.level == logging.CRITICAL
        assert console_levels(logger) == [TRACE]

    def test_a_level_change_moves_the_roots_log_file(self, kept_levels, tmp_path):
        """The root's log file takes the new level, as a new root file would."""
        log_file = tmp_path / "run.log"
        settings = {"enable_colors": False, "output_file": str(log_file)}
        LoggerFactory.initialize({"level": "INFO", **settings})
        root = logging.getLogger()
        try:
            root_files = [
                h for h in file_handlers(root) if Path(h.baseFilename) == log_file
            ]
            assert [h.level for h in root_files] == [logging.INFO]

            LoggerFactory.initialize({"level": "DEBUG", **settings})

            assert [h.level for h in root_files] == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path)

    def test_an_explicit_level_from_cli_false_sets_its_own_level(self, kept_levels):
        """A call that says level_from_cli False brings its level past the flag's."""
        setup_logging(debug=True)
        logger = LoggerFactory.get_logger(unfeatured_name("relevel_probe_false"))

        LoggerFactory.initialize(
            {"level": "WARNING", "enable_colors": True, "level_from_cli": False}
        )

        assert console_levels(logger) == [logging.WARNING]

    def test_an_unflagged_cli_setup_ends_the_flags_level(self, kept_levels):
        """After --debug, a CLI setup with no flag lets a config's level win again."""
        setup_logging(debug=True)
        setup_logging()
        logger = LoggerFactory.get_logger(unfeatured_name("relevel_probe_unflagged"))

        LoggerFactory.initialize({"level": "INFO", "enable_colors": True})

        assert console_levels(logger) == [logging.INFO]

    def test_a_flag_level_leaves_the_log_files_at_the_run_s_level(
        self, kept_levels, tmp_path
    ):
        """After --debug, a run at INFO keeps DEBUG consoles and INFO log files.

        debug_file_logging is off, so a PANTHER logger's file follows the run's
        level as the root's and a library's do.
        """
        setup_logging(debug=True)
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize(
            {
                "level": "INFO",
                "enable_colors": True,
                "output_file": str(log_file),
                "debug_file_logging": False,
            }
        )
        panther_logger = LoggerFactory.get_logger(unfeatured_name("flag_level_probe"))
        library = LoggerFactory.get_logger(unfeatured_name("logging.flag_level_probe"))
        root = logging.getLogger()
        try:
            for logger in (panther_logger, library, root):
                assert [
                    h.level
                    for h in file_handlers(logger)
                    if Path(h.baseFilename) == log_file
                ] == [logging.INFO]
            assert console_levels(panther_logger) == [logging.DEBUG]
            assert console_levels(root) == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize(
        ("flags", "run_level", "debug_file_logging", "console", "file"),
        [
            ({"debug": True}, "TRACE", True, logging.DEBUG, TRACE),
            ({"verbose": True}, "DEBUG", False, logging.INFO, logging.DEBUG),
        ],
        ids=["debug-flag-trace-run", "verbose-flag-debug-run"],
    )
    def test_a_flag_level_leaves_an_earlier_logger_s_file_at_the_run_s_level(
        self, kept_levels, tmp_path, flags, run_level, debug_file_logging, console, file
    ):
        """A logger made under a flag writes the run's level to the log file.

        Its console and the root's keep the flag's level, while the logger, its
        file handler and the root's file take the run's level, TRACE included.
        """
        setup_logging(**flags)
        logger = LoggerFactory.get_logger(unfeatured_name("flag_level_earlier"))
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize(
            {
                "level": run_level,
                "enable_colors": True,
                "output_file": str(log_file),
                "debug_file_logging": debug_file_logging,
            }
        )
        root = logging.getLogger()
        try:
            assert logger.level == file
            for target in (logger, root):
                assert console_levels(target) == [console]
                assert [
                    h.level
                    for h in file_handlers(target)
                    if Path(h.baseFilename) == log_file
                ] == [file]
        finally:
            close_handlers_under(tmp_path)

    def test_a_level_that_names_none_changes_nothing_under_a_flag(
        self, kept_levels, tmp_path
    ):
        """After --debug, a run whose level names no level raises nothing.

        The consoles and the log file keep the flag's level.
        """
        setup_logging(debug=True)
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize(
            {"level": "bogus", "enable_colors": True, "output_file": str(log_file)}
        )
        root = logging.getLogger()
        try:
            assert console_levels(root) == [logging.DEBUG]
            assert [
                h.level for h in file_handlers(root) if Path(h.baseFilename) == log_file
            ] == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path)

    def test_ending_the_flags_mark_puts_the_log_files_at_the_consoles_level(
        self, kept_levels, tmp_path
    ):
        """A call that ends the mark with no level of its own leaves no file level.

        After --debug and a run at INFO, the log files follow the consoles'
        DEBUG again.
        """
        setup_logging(debug=True)
        LoggerFactory.initialize({"level": "INFO", "enable_colors": True})
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize(
            {
                "enable_colors": True,
                "level_from_cli": False,
                "output_file": str(log_file),
                "debug_file_logging": False,
            }
        )
        root = logging.getLogger()
        try:
            assert [
                h.level for h in file_handlers(root) if Path(h.baseFilename) == log_file
            ] == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path)

    def test_a_flag_level_leaves_a_later_root_file_at_the_run_s_level(
        self, kept_levels, tmp_path
    ):
        """After --debug, the root's log file made by a run's second call is at INFO.

        The run first brings its level, then the same level with the log file,
        as ExperimentManager does; the consoles keep the flag's DEBUG.
        """
        setup_logging(debug=True)
        LoggerFactory.initialize({"level": "INFO", "enable_colors": True})
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize(
            {"level": "INFO", "enable_colors": True, "output_file": str(log_file)}
        )
        root = logging.getLogger()
        try:
            assert console_levels(root) == [logging.DEBUG]
            assert [
                h.level for h in file_handlers(root) if Path(h.baseFilename) == log_file
            ] == [logging.INFO]
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize(
        ("flags", "console"),
        [({"debug": True}, logging.DEBUG), ({"verbose": True}, logging.INFO)],
        ids=["debug-flag", "verbose-flag"],
    )
    def test_a_logger_made_after_a_flagged_trace_run_writes_trace_to_its_file(
        self, kept_levels, tmp_path, flags, console
    ):
        """A logger made after a run at TRACE under a flag passes TRACE records.

        No feature entry sets it, so the logger and its log file take the
        run's TRACE, while its console keeps the flag's level.
        """
        setup_logging(**flags)
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize(
            {
                "level": "TRACE",
                "enable_colors": True,
                "output_file": str(log_file),
                "debug_file_logging": True,
            }
        )
        logger = LoggerFactory.get_logger(unfeatured_name("flag_trace_later"))
        try:
            assert logger.level == TRACE
            assert console_levels(logger) == [console]
            assert [
                h.level
                for h in file_handlers(logger)
                if Path(h.baseFilename) == log_file
            ] == [TRACE]
        finally:
            close_handlers_under(tmp_path)

    def test_a_flag_given_again_drops_the_earlier_run_s_file_level(
        self, kept_levels, tmp_path
    ):
        """--debug given again after a run at WARNING puts the log files at DEBUG.

        A later call that brings only the log file opens the root's file at
        the flag's level, not at the earlier run's.
        """
        setup_logging(debug=True)
        LoggerFactory.initialize({"level": "WARNING", "enable_colors": True})
        setup_logging(debug=True)
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize({"enable_colors": True, "output_file": str(log_file)})
        root = logging.getLogger()
        try:
            assert [
                h.level for h in file_handlers(root) if Path(h.baseFilename) == log_file
            ] == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize("prefix", ["entry_probe", "logging.entry_probe"])
    @pytest.mark.parametrize("flags", [None, {"debug": True}, {"verbose": True}])
    @pytest.mark.parametrize("made", ["before", "after", "after, asked again"])
    def test_a_trace_run_writes_a_feature_entry_s_loggers_trace_lines_to_the_file(
        self, kept_levels, tmp_path, made, flags, prefix
    ):
        """In a run at TRACE, a logger an entry sets writes TRACE to the log file.

        Its console keeps the entry's INFO, with or without a flag, for a
        PANTHER logger and a library's (one named after a loaded module), and
        whether the logger was made before the run or in it. One made before is
        not asked for again: the run's level and the update alone move it.
        """
        name = unfeatured_name(prefix)
        if flags is not None:
            setup_logging(**flags)
        if made == "before":
            logger = LoggerFactory.get_feature_logger(name, "trace_run_feature")
        log_file = tmp_path / "run.log"
        feature_levels = {"trace_run_feature": "INFO"}
        LoggerFactory.initialize(
            {
                "level": "TRACE",
                "enable_colors": True,
                "output_file": str(log_file),
                "feature_levels": feature_levels,
            }
        )
        LoggerFactory.update_all_feature_levels(feature_levels)
        if made != "before":
            logger = LoggerFactory.get_feature_logger(name, "trace_run_feature")
        if made == "after, asked again":
            assert LoggerFactory.get_feature_logger(name, "trace_run_feature") is logger
        try:
            logger.trace("trace line of the entry")

            assert console_levels(logger) == [logging.INFO]
            assert "trace line of the entry" in log_file.read_text(encoding="utf-8")
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize("flags", [None, {"debug": True}])
    @pytest.mark.parametrize("made_at", ["INFO", "TRACE"])
    @pytest.mark.parametrize(
        ("prefix", "debug_file_logging", "file_level_after"),
        [
            ("trace_run_turned", True, "DEBUG"),
            ("logging.trace_run_turned", True, "INFO"),
            ("logging.trace_run_turned", False, "INFO"),
        ],
    )
    def test_a_run_that_turns_to_trace_and_back_takes_a_feature_entry_s_logger_along(
        self,
        kept_levels,
        tmp_path,
        prefix,
        debug_file_logging,
        file_level_after,
        made_at,
        flags,
    ):
        """A new run level alone moves an entry's logger and file across DEBUG.

        The console keeps the entry's level all along. A library's file takes
        the run's level, whatever debug_file_logging, and a logger made in the
        run at TRACE ends where one made before it does. Under a flag the log
        files' level, not the consoles', says that the run left TRACE.
        """
        if flags is not None:
            setup_logging(**flags)
        settings = {
            "enable_colors": False,
            "output_file": str(tmp_path / "run.log"),
            "debug_file_logging": debug_file_logging,
        }
        LoggerFactory.initialize(
            {
                "level": made_at,
                "feature_levels": {"trace_run_feature": "WARNING"},
                **settings,
            }
        )
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name(prefix), "trace_run_feature"
        )
        try:
            [file_handler] = file_handlers(logger)

            LoggerFactory.initialize({"level": "TRACE", **settings})
            in_the_trace_run = (logger.level, file_handler.level)
            LoggerFactory.initialize({"level": "INFO", **settings})

            assert in_the_trace_run == (TRACE, TRACE)
            assert (logger.level, file_handler.level) == (
                logging.DEBUG,
                logging.getLevelName(file_level_after),
            )
            assert console_levels(logger) == [logging.WARNING]
        finally:
            close_handlers_under(tmp_path)

    def test_a_library_s_file_takes_each_new_run_s_level_beside_an_entry(
        self, kept_levels, tmp_path
    ):
        """After a run at TRACE, one at DEBUG has a library's file at DEBUG.

        The file was at INFO before the run at TRACE: it takes the new run's
        level, not that old one.
        """
        settings = {"enable_colors": False, "output_file": str(tmp_path / "run.log")}
        feature_levels = {"trace_run_feature": "INFO"}
        LoggerFactory.initialize(
            {"level": "INFO", "feature_levels": feature_levels, **settings}
        )
        library = LoggerFactory.get_feature_logger(
            unfeatured_name("logging.trace_run_library"), "trace_run_feature"
        )
        try:
            [file_handler] = file_handlers(library)
            levels = [file_handler.level]
            for level in ("TRACE", "DEBUG"):
                LoggerFactory.initialize({"level": level, **settings})
                levels.append(file_handler.level)

            assert levels == [logging.INFO, TRACE, logging.DEBUG]
        finally:
            close_handlers_under(tmp_path)

    def test_between_runs_not_at_trace_a_library_s_file_waits_for_the_level_walk(
        self, kept_levels, tmp_path
    ):
        """From a run at INFO to one at DEBUG, a library's file beside an entry stays.

        The level walk then gives it the new run's level. This pins earlier
        behaviour: only a run at TRACE is taken along at once.
        """
        settings = {"enable_colors": False, "output_file": str(tmp_path / "run.log")}
        feature_levels = {"trace_run_feature": "INFO"}
        LoggerFactory.initialize(
            {"level": "INFO", "feature_levels": feature_levels, **settings}
        )
        library = LoggerFactory.get_feature_logger(
            unfeatured_name("logging.trace_run_ordinary"), "trace_run_feature"
        )
        try:
            [file_handler] = file_handlers(library)

            LoggerFactory.initialize({"level": "DEBUG", **settings})
            before_the_walk = file_handler.level
            LoggerFactory.update_all_feature_levels(feature_levels)

            assert (before_the_walk, file_handler.level) == (
                logging.INFO,
                logging.DEBUG,
            )
        finally:
            close_handlers_under(tmp_path)

    def test_an_entry_that_becomes_trace_with_the_run_is_taken_at_once(
        self, kept_levels, tmp_path
    ):
        """A run at TRACE that brings a TRACE entry lowers its logger and file.

        The level walk that follows finds them there and leaves them.
        """
        settings = {"enable_colors": False, "output_file": str(tmp_path / "run.log")}
        LoggerFactory.initialize(
            {
                "level": "INFO",
                "feature_levels": {"trace_run_feature": "INFO"},
                **settings,
            }
        )
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name("trace_run_entry_at_it"), "trace_run_feature"
        )
        feature_levels = {"trace_run_feature": "TRACE"}
        try:
            [file_handler] = file_handlers(logger)

            LoggerFactory.initialize(
                {"level": "TRACE", "feature_levels": feature_levels, **settings}
            )
            before_the_walk = (logger.level, file_handler.level)
            LoggerFactory.update_all_feature_levels(feature_levels)

            assert before_the_walk == (TRACE, TRACE)
            assert (logger.level, file_handler.level) == (TRACE, TRACE)
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize("levels", [["DEBUG"], ["TRACE", "INFO"]])
    def test_a_run_not_at_trace_leaves_an_entry_s_logger_its_owner_put_at_trace(
        self, kept_levels, tmp_path, levels
    ):
        """A new run level above TRACE does not raise an owner's own TRACE.

        Neither from one such run to the next, nor after a run at TRACE, which
        moves only the log file and gives it back.
        """
        settings = {"enable_colors": False, "output_file": str(tmp_path / "run.log")}
        LoggerFactory.initialize(
            {
                "level": "INFO",
                "feature_levels": {"trace_run_feature": "INFO"},
                **settings,
            }
        )
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name("trace_run_owner_at_it"), "trace_run_feature"
        )
        # As an owner that wants its own TRACE lines
        logger.setLevel(TRACE)
        try:
            [file_handler] = file_handlers(logger)

            for level in levels:
                LoggerFactory.initialize({"level": level, **settings})

            assert (logger.level, file_handler.level) == (TRACE, logging.DEBUG)
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize("first_entries", [{}, {"trace_run_feature": "TRACE"}])
    def test_a_logger_made_at_trace_without_its_entry_leaves_trace_with_the_run(
        self, kept_levels, tmp_path, first_entries
    ):
        """A logger made at TRACE goes to DEBUG when the run leaves TRACE.

        No entry at DEBUG or above set it when it was made: it had none, or
        one at TRACE. The entry that came later in the run at TRACE does not
        make that TRACE its owner's.
        """
        settings = {"enable_colors": False, "output_file": str(tmp_path / "run.log")}
        LoggerFactory.initialize(
            {"level": "TRACE", "feature_levels": first_entries, **settings}
        )
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name("trace_run_made_at_it"), "trace_run_feature"
        )
        feature_levels = {"trace_run_feature": "INFO"}
        try:
            [file_handler] = file_handlers(logger)

            LoggerFactory.initialize(
                {"level": "TRACE", "feature_levels": feature_levels, **settings}
            )
            LoggerFactory.update_all_feature_levels(feature_levels)
            in_the_trace_run = (logger.level, file_handler.level)
            LoggerFactory.initialize({"level": "INFO", **settings})

            assert in_the_trace_run == (TRACE, TRACE)
            assert (logger.level, file_handler.level) == (logging.DEBUG,) * 2
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize("when", ["before the run", "in the run"])
    def test_a_trace_run_leaves_an_entry_s_logger_its_owner_set_to_notset(
        self, kept_levels, tmp_path, when
    ):
        """A logger its owner set to NOTSET follows its parent in every run.

        Neither the run at TRACE nor the next one at INFO gives it a level of
        its own, whether its owner set it before the run at TRACE or in it.
        """
        feature_levels = {"trace_run_feature": "INFO"}

        def run(level):
            LoggerFactory.initialize(
                {
                    "level": level,
                    "enable_colors": False,
                    "output_file": str(tmp_path / "run.log"),
                    "feature_levels": feature_levels,
                }
            )
            LoggerFactory.update_all_feature_levels(feature_levels)

        run("INFO")
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name("trace_run_notset"), "trace_run_feature"
        )
        levels = []
        try:
            if when == "before the run":
                logger.setLevel(logging.NOTSET)
            run("TRACE")
            if when == "in the run":
                logger.setLevel(logging.NOTSET)
                LoggerFactory.update_all_feature_levels(feature_levels)
            levels.append(logger.level)
            run("INFO")
            levels.append(logger.level)

            assert levels == [logging.NOTSET] * 2
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize(("run", "entry"), [("TRACE", "INFO"), ("INFO", "TRACE")])
    def test_a_second_request_leaves_the_log_file_a_loggers_owner_added(
        self, kept_levels, tmp_path, run, entry
    ):
        """A second request takes TRACE to the factory's log file only.

        The file handler the logger's owner added beside it keeps its level.
        """
        LoggerFactory.initialize(
            {
                "level": run,
                "enable_colors": False,
                "output_file": str(tmp_path / "run.log"),
                "feature_levels": {"trace_run_feature": entry},
            }
        )
        name = unfeatured_name("trace_run_own")
        logger = LoggerFactory.get_feature_logger(name, "trace_run_feature")
        [factory_file] = file_handlers(logger)
        own_file = logging.FileHandler(tmp_path / "own.log")
        own_file.setLevel(logging.DEBUG)
        logger.addHandler(own_file)
        try:
            LoggerFactory.get_feature_logger(name, "trace_run_feature")

            assert (factory_file.level, own_file.level) == (TRACE, logging.DEBUG)
        finally:
            close_handlers_under(tmp_path)

    def test_a_second_request_in_a_trace_run_leaves_a_logger_its_owner_took_over(
        self, kept_levels, tmp_path
    ):
        """A logger with none of the factory's handlers does not take the run's TRACE.

        Its owner replaced them, as a test case does, so it has no log file of
        the run's to write TRACE lines to.
        """
        LoggerFactory.initialize(
            {
                "level": "TRACE",
                "enable_colors": False,
                "feature_levels": {"trace_run_feature": "INFO"},
            }
        )
        name = unfeatured_name("trace_run_taken_over")
        logger = LoggerFactory.get_feature_logger(name, "trace_run_feature")
        logger.handlers.clear()
        logger.setLevel(logging.DEBUG)
        own_file = logging.FileHandler(tmp_path / "own.log")
        logger.addHandler(own_file)
        try:
            LoggerFactory.get_feature_logger(name, "trace_run_feature")

            assert logger.level == logging.DEBUG
        finally:
            close_handlers_under(tmp_path, logger)

    def test_without_debug_file_logging_a_trace_run_leaves_an_entry_s_file_at_it(
        self, kept_levels, tmp_path
    ):
        """With debug_file_logging off, an entry's log file keeps the entry's level.

        The file takes none of the logger's TRACE lines, so the logger stays
        at DEBUG; a library's file takes the run's level all the same.
        """
        LoggerFactory.initialize(
            {
                "level": "TRACE",
                "enable_colors": False,
                "output_file": str(tmp_path / "run.log"),
                "debug_file_logging": False,
                "feature_levels": {"trace_run_feature": "INFO"},
            }
        )
        panther_logger = LoggerFactory.get_feature_logger(
            unfeatured_name("trace_run_entry_only"), "trace_run_feature"
        )
        library = LoggerFactory.get_feature_logger(
            unfeatured_name("logging.trace_run_entry_only"), "trace_run_feature"
        )
        try:
            levels = [
                (logger.level, [h.level for h in file_handlers(logger)])
                for logger in (panther_logger, library)
            ]
            LoggerFactory.update_all_feature_levels({"trace_run_feature": "INFO"})

            assert levels == [(logging.DEBUG, [logging.INFO]), (TRACE, [TRACE])]
            assert [
                (logger.level, [h.level for h in file_handlers(logger)])
                for logger in (panther_logger, library)
            ] == levels
        finally:
            close_handlers_under(tmp_path)

    def test_a_trace_run_leaves_a_feature_entry_s_silenced_logger_to_its_owner(
        self, kept_levels, tmp_path
    ):
        """A run at TRACE does not open an entry's logger its owner raised.

        Neither the update, nor a second request, nor a later run level does;
        after the entry itself went to TRACE and back, the owner's level is
        back too.
        """
        settings = {"enable_colors": False, "output_file": str(tmp_path / "run.log")}
        feature_levels = {"trace_run_feature": "ERROR"}
        LoggerFactory.initialize(
            {"level": "TRACE", "feature_levels": feature_levels, **settings}
        )
        name = unfeatured_name("trace_run_silenced")
        logger = LoggerFactory.get_feature_logger(name, "trace_run_feature")
        # As a tracker that silences its own logger
        logger.setLevel(logging.CRITICAL)
        levels = []
        try:
            LoggerFactory.update_all_feature_levels(feature_levels)
            levels.append(logger.level)
            LoggerFactory.get_feature_logger(name, "trace_run_feature")
            levels.append(logger.level)
            LoggerFactory.initialize({"level": "DEBUG", **settings})
            LoggerFactory.initialize({"level": "TRACE", **settings})
            levels.append(logger.level)
            LoggerFactory.update_all_feature_levels({"trace_run_feature": "TRACE"})
            LoggerFactory.update_all_feature_levels(feature_levels)
            levels.append(logger.level)

            assert levels == [logging.CRITICAL] * 4
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize("then", ["update", "second request", "second run"])
    def test_a_logger_its_owner_silences_in_a_trace_run_stays_silent(
        self, kept_levels, tmp_path, then
    ):
        """An owner's level set after the logger crossed to TRACE is the owner's.

        The logger was made before the run at TRACE, which moved it from DEBUG:
        the DEBUG it kept does not outrank the CRITICAL set later.
        """
        feature_levels = {"trace_run_feature": "INFO"}
        name = unfeatured_name("trace_run_silenced_later")
        logger = LoggerFactory.get_feature_logger(name, "trace_run_feature")

        def run_at_trace(log_file):
            LoggerFactory.initialize(
                {
                    "level": "TRACE",
                    "enable_colors": False,
                    "output_file": str(tmp_path / log_file),
                    "feature_levels": feature_levels,
                }
            )
            LoggerFactory.update_all_feature_levels(feature_levels)

        try:
            run_at_trace("first.log")
            crossed = logger.level
            logger.setLevel(logging.CRITICAL)
            if then == "update":
                LoggerFactory.update_all_feature_levels(feature_levels)
            elif then == "second request":
                LoggerFactory.get_feature_logger(name, "trace_run_feature")
            else:
                run_at_trace("second.log")

            assert (crossed, logger.level) == (TRACE, logging.CRITICAL)
        finally:
            close_handlers_under(tmp_path)

    def test_a_notset_run_level_changes_nothing_under_a_flag(
        self, kept_levels, tmp_path
    ):
        """After --debug, a first run at NOTSET leaves loggers and log files at DEBUG.

        The run brings its level, then the same level with the log file. A
        logger made before the run, one made after it and the root all sit at
        DEBUG, and so do their log files. The NOTSET level is dropped and
        changes nothing, so a run after an earlier one in the same process
        keeps the log files' level that run set.
        """
        setup_logging(debug=True)
        earlier = LoggerFactory.get_logger(unfeatured_name("notset_run_earlier"))
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize({"level": "NOTSET", "enable_colors": True})
        LoggerFactory.initialize(
            {"level": "NOTSET", "enable_colors": True, "output_file": str(log_file)}
        )
        later = LoggerFactory.get_logger(unfeatured_name("notset_run_later"))
        root = logging.getLogger()
        try:
            for target in (earlier, later, root):
                assert target.level == logging.DEBUG
                assert [
                    h.level
                    for h in file_handlers(target)
                    if Path(h.baseFilename) == log_file
                ] == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path)

    def test_a_notset_run_level_leaves_an_entry_s_logger_at_debug(
        self, kept_levels, tmp_path
    ):
        """A run at NOTSET counts for nothing beside an entry.

        The entry's logger and its log file stay at DEBUG after the update, as
        in a run at any level but TRACE.
        """
        feature_levels = {"notset_run_feature": "INFO"}
        LoggerFactory.initialize(
            {
                "level": "NOTSET",
                "enable_colors": False,
                "output_file": str(tmp_path / "run.log"),
                "feature_levels": feature_levels,
            }
        )
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name("notset_run_entry"), "notset_run_feature"
        )
        try:
            [file_handler] = file_handlers(logger)

            LoggerFactory.update_all_feature_levels(feature_levels)

            assert (logger.level, file_handler.level) == (logging.DEBUG,) * 2
        finally:
            close_handlers_under(tmp_path)

    def test_feature_levels_reach_a_logger_by_its_passed_feature(self, kept_levels):
        """A logger whose name the registry gives no feature takes its passed one's.

        The entry arrives with a later run, after the logger was made.
        """
        LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name("relevel_probe_passed"), "relevel_passed_feature"
        )
        assert console_levels(logger) == [logging.ERROR]

        feature_levels = {"relevel_passed_feature": "WARNING"}
        LoggerFactory.initialize(
            {"level": "DEBUG", "enable_colors": False, "feature_levels": feature_levels}
        )
        LoggerFactory.update_all_feature_levels(feature_levels)

        assert console_levels(logger) == [logging.WARNING]

    def test_a_library_logger_s_file_takes_its_passed_feature_s_entry(
        self, kept_levels, tmp_path
    ):
        """A library logger the registry gives no feature follows its passed one.

        The entry arrives with a later run, after the logger was made: its
        console and its log file both take the entry's DEBUG, below the run's
        WARNING.
        """
        log_file = tmp_path / "run.log"
        settings = {"enable_colors": True, "output_file": str(log_file)}
        LoggerFactory.initialize({"level": "ERROR", **settings})
        # The name's first part is a loaded module outside panther
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name("logging.passed_feature_probe"), "library_passed_feature"
        )
        try:
            feature_levels = {"library_passed_feature": "DEBUG"}
            LoggerFactory.initialize(
                {"level": "WARNING", "feature_levels": feature_levels, **settings}
            )
            LoggerFactory.update_all_feature_levels(feature_levels)

            assert console_levels(logger) == [logging.DEBUG]
            assert [
                h.level
                for h in file_handlers(logger)
                if Path(h.baseFilename) == log_file
            ] == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path)

    def test_a_library_logger_made_with_a_featured_passed_feature_files_at_it(
        self, kept_levels, tmp_path
    ):
        """A library logger made after its passed feature's entry files at it.

        The entry is in the run before the logger is made, so its levels come
        from its creation, with no later update: its console and its log file
        both take the entry's DEBUG, below the run's ERROR.
        """
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize(
            {
                "level": "ERROR",
                "enable_colors": True,
                "output_file": str(log_file),
                "feature_levels": {"library_created_feature": "DEBUG"},
            }
        )
        # The name's first part is a loaded module outside panther
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name("logging.created_feature_probe"), "library_created_feature"
        )
        try:
            assert console_levels(logger) == [logging.DEBUG]
            assert [
                h.level
                for h in file_handlers(logger)
                if Path(h.baseFilename) == log_file
            ] == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path)

    def test_a_logger_pickles_while_the_factory_answers_getlogger(self):
        """A pickled logger is the same logger again, and so is the root logger.

        pickle names the function logging.getLogger holds, and finds it only by
        its name in its module.
        """
        logger = logging.getLogger(unfeatured_name("pickled_probe"))
        try:
            held = pickle.loads(pickle.dumps({"logger": logger, "root": logging.root}))

            assert held["logger"] is logger
            assert held["root"] is logging.root
        finally:
            close_handlers_under(Path("nowhere"), logger)

    @pytest.mark.parametrize("walk", ["run level", "update", "initialize"])
    def test_a_logger_made_in_another_thread_while_the_levels_change_takes_them(
        self, kept_levels, monkeypatch, tmp_path, walk
    ):
        """The change comes after the logger read its level and before it is made.

        Its console and, with debug_file_logging off, its log file take the new
        level, whichever way it comes.
        """
        settings = {
            "enable_colors": False,
            "debug_file_logging": False,
            "output_file": str(tmp_path / "run.log"),
        }
        LoggerFactory.initialize({"level": "INFO", **settings})
        name = unfeatured_name("raced_probe")
        other = OtherThread(lambda: LoggerFactory.get_logger(name, "raced_feature"))
        set_formatter = logging.Handler.setFormatter

        def set_formatter_late(handler, formatter):
            # After the handler took its level, before the logger holds it
            other.pause()
            set_formatter(handler, formatter)

        monkeypatch.setattr(logging.Handler, "setFormatter", set_formatter_late)
        entries = {"raced_feature": "ERROR"}
        changes = {
            "run level": lambda: LoggerFactory.initialize(
                {"level": "ERROR", **settings}
            ),
            "update": lambda: LoggerFactory.update_all_feature_levels(entries),
            "initialize": lambda: initialize_with_entries(entries),
        }

        logger = other.meanwhile(changes[walk])

        try:
            assert console_levels(logger) == [logging.ERROR]
            assert [h.level for h in file_handlers(logger)] == [logging.ERROR]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_log_file_opened_while_the_level_changes_takes_the_new_level(
        self, kept_levels, monkeypatch, tmp_path
    ):
        """The level changes once the file is open and before the logger holds it."""
        settings = {
            "enable_colors": False,
            "debug_file_logging": False,
            "output_file": str(tmp_path / "run.log"),
        }
        LoggerFactory.initialize({"level": "INFO", **settings})
        name = unfeatured_name("raced_log_probe")
        other = OtherThread(lambda: LoggerFactory.get_logger(name))
        set_level = logging.Handler.setLevel

        def set_level_late(handler, level):
            if isinstance(handler, logging.FileHandler):
                other.pause()
            set_level(handler, level)

        monkeypatch.setattr(logging.Handler, "setLevel", set_level_late)

        logger = other.meanwhile(
            lambda: LoggerFactory.initialize({"level": "ERROR", **settings})
        )

        try:
            assert [h.level for h in file_handlers(logger)] == [logging.ERROR]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_two_threads_that_ask_for_a_new_logger_give_it_one_console_handler(
        self, monkeypatch, tmp_path
    ):
        """The second asks while the first makes the handler; both get the logger."""
        LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
        name = unfeatured_name("two_consoles_probe")
        other = OtherThread(lambda: LoggerFactory.get_logger(name))
        init = logging.StreamHandler.__init__

        def init_then_wait(handler, stream=None):
            init(handler, stream)
            other.pause()

        monkeypatch.setattr(logging.StreamHandler, "__init__", init_then_wait)
        mine = []

        logger = other.meanwhile(lambda: mine.append(LoggerFactory.get_logger(name)))

        try:
            assert mine == [logger]
            assert len(console_handlers(logger)) == 1
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_logger_made_as_console_to_ends_does_not_keep_the_blocks_stream(
        self, monkeypatch, tmp_path
    ):
        """The block ends once the handler has read its stream."""
        LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
        name = unfeatured_name("late_console_probe")
        other = OtherThread(lambda: LoggerFactory.get_logger(name))
        init = logging.StreamHandler.__init__

        def init_then_wait(handler, stream=None):
            init(handler, stream)
            other.pause()

        monkeypatch.setattr(logging.StreamHandler, "__init__", init_then_wait)
        sink = io.StringIO()
        block = LoggerFactory.console_to(sink)
        block.__enter__()

        logger = other.meanwhile(lambda: block.__exit__(None, None, None))

        try:
            assert console_handlers(logger)[0].stream is sys.stdout
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_logger_made_as_console_to_starts_does_not_keep_the_blocks_stream(
        self, tmp_path
    ):
        """No logger stays on the stream of a block that ended.

        One thread starts and ends blocks while this one makes loggers. Python
        switches between them as often as it can, so that many are made just as
        a block starts.
        """
        LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
        done = threading.Event()

        def start_and_end_blocks():
            while not done.is_set():
                with LoggerFactory.console_to(io.StringIO()):
                    pass

        blocks = threading.Thread(target=start_and_end_blocks, daemon=True)
        interval = sys.getswitchinterval()
        loggers = []
        sys.setswitchinterval(1e-6)
        try:
            blocks.start()
            for _ in range(400):
                loggers.append(
                    LoggerFactory.get_logger(unfeatured_name("early_console_probe"))
                )
        finally:
            sys.setswitchinterval(interval)
            done.set()
            blocks.join(timeout=60)

        try:
            assert not blocks.is_alive()
            streams = [console_handlers(logger)[0].stream for logger in loggers]
            assert [x for x in streams if x is not sys.stdout] == []
        finally:
            close_handlers_under(tmp_path, *loggers)
            # Each level change of a later test would walk over them
            for logger in loggers:
                logging.Logger.manager.loggerDict.pop(logger.name)

    def test_a_level_change_as_quiet_console_ends_is_kept(self, kept_levels, tmp_path):
        """The run's level changes while the block gives the levels back."""
        settings = {"enable_colors": False}
        LoggerFactory.initialize({"level": "INFO", **settings})
        logger = LoggerFactory.get_logger(unfeatured_name("quiet_end_probe"))
        block = LoggerFactory.quiet_console(logging.CRITICAL)
        block.__enter__()
        other = OtherThread(lambda: block.__exit__(None, None, None))
        set_level = logging.Handler.setLevel

        def set_level_late(handler, level):
            other.pause()
            set_level(handler, level)

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(logging.Handler, "setLevel", set_level_late)
            other.meanwhile(
                lambda: LoggerFactory.initialize({"level": "ERROR", **settings})
            )

        try:
            assert console_levels(logger) == [logging.ERROR]
        finally:
            close_handlers_under(tmp_path, logger)

    @pytest.mark.parametrize("entry", ["ERROR", "DEBUG"])
    def test_a_level_update_inside_quiet_console_waits_for_its_end(
        self, kept_levels, tmp_path, entry
    ):
        """update_all_feature_levels keeps the floor, and its level comes after it."""
        LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
        logger = LoggerFactory.get_logger(
            unfeatured_name("quiet_update_probe"), "quiet_update"
        )
        try:
            with LoggerFactory.quiet_console(logging.CRITICAL):
                LoggerFactory.update_all_feature_levels({"quiet_update": entry})
                assert console_levels(logger) == [logging.CRITICAL]

            assert console_levels(logger) == [getattr(logging, entry)]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_first_initialize_inside_quiet_console_keeps_the_root_quiet(self):
        """The root's console is made at the floor, and takes its level after it."""
        with LoggerFactory.quiet_console(logging.CRITICAL):
            LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
            assert console_levels(logging.root) == [logging.CRITICAL]

        assert console_levels(logging.root) == [logging.INFO]

    def test_a_level_change_as_quiet_console_starts_is_kept(
        self, kept_levels, monkeypatch, tmp_path
    ):
        """The level changes once the block has read the one to give back."""
        settings = {"enable_colors": False}
        LoggerFactory.initialize({"level": "INFO", **settings})
        logger = LoggerFactory.get_logger(unfeatured_name("quiet_start_probe"))
        console = console_handlers(logger)[0]
        block = LoggerFactory.quiet_console(logging.CRITICAL)
        other = OtherThread(block.__enter__)

        def read_level(handler):
            level = vars(handler)["level"]
            if handler is console:
                other.pause()
            return level

        def write_level(handler, level):
            vars(handler)["level"] = level

        monkeypatch.setattr(
            type(console), "level", property(read_level, write_level), raising=False
        )

        other.meanwhile(
            lambda: LoggerFactory.initialize({"level": "DEBUG", **settings})
        )

        try:
            assert console_levels(logger) == [logging.CRITICAL]
            block.__exit__(None, None, None)
            assert console_levels(logger) == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_quiet_console_may_end_while_a_level_is_noted_for_its_end(
        self, kept_levels, monkeypatch, tmp_path
    ):
        """The block ends once the level change has seen that it runs."""
        settings = {"enable_colors": False}
        LoggerFactory.initialize({"level": "INFO", **settings})
        logger = LoggerFactory.get_logger(unfeatured_name("quiet_note_probe"))
        console = console_handlers(logger)[0]
        block = LoggerFactory.quiet_console(logging.CRITICAL)
        block.__enter__()

        def change():
            LoggerFactory.initialize({"level": "DEBUG", **settings})
            return "changed"

        other = OtherThread(change)

        def hash_late(handler):
            # The change looks for the handler's place in the block's notes
            if handler is console:
                other.pause()
            return object.__hash__(handler)

        monkeypatch.setattr(logging.Handler, "__hash__", hash_late)

        told = other.meanwhile(lambda: block.__exit__(None, None, None))

        try:
            assert told == "changed"
            assert console_levels(logger) == [logging.DEBUG]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_logger_made_as_quiet_console_ends_does_not_stay_quiet(
        self, monkeypatch, tmp_path
    ):
        """The block ends once the handler has read the floor."""
        LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
        name = unfeatured_name("late_quiet_probe")
        other = OtherThread(lambda: LoggerFactory.get_logger(name))
        set_level = logging.Handler.setLevel

        def set_level_late(handler, level):
            other.pause()
            set_level(handler, level)

        monkeypatch.setattr(logging.Handler, "setLevel", set_level_late)
        block = LoggerFactory.quiet_console(logging.CRITICAL)
        block.__enter__()

        logger = other.meanwhile(lambda: block.__exit__(None, None, None))

        try:
            assert console_levels(logger) == [logging.INFO]
        finally:
            close_handlers_under(tmp_path, logger)

    def test_making_a_logger_waits_for_no_lock_another_thread_holds_crosswise(
        self, tmp_path
    ):
        """logging.config, a file that closes and a new logger never lock each other.

        logging.config asks for loggers while it holds logging's lock, and a
        file handler takes that lock while it holds its own to close. Each does
        so here while another thread makes a logger that logs how its level was
        chosen. In a process of its own, which ends itself when it hangs: a
        thread that waited for good with logging's lock would stop the tests
        too.
        """
        script = tmp_path / "locks.py"
        script.write_text(LOCKS_SCRIPT.format(folder=str(tmp_path)))

        done = subprocess.run(
            [sys.executable, "-B", str(script)],
            capture_output=True,
            text=True,
            timeout=300,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
        )

        told = [line for line in done.stdout.splitlines() if not line[:2] == "20"]
        assert told == [
            "made docker_builder",
            "made docker_registry",
            "no thread waits",
        ], (
            done.stdout[-3000:] + done.stderr[-3000:]
        )

    @pytest.mark.parametrize("none", [None, {}])
    def test_a_run_without_an_earlier_runs_entry_gives_its_logger_the_runs_level(
        self, kept_levels, tmp_path, none
    ):
        """The second run has the first one's level and no entry any more.

        A call that does not name feature_levels, as the experiment manager's
        second one, leaves the levels just set.
        """
        settings = {
            "enable_colors": False,
            "level": "INFO",
            "debug_file_logging": False,
            "output_file": str(tmp_path / "run.log"),
        }
        entries = {"dropped_feature": "WARNING", "kept_feature": "ERROR"}
        LoggerFactory.initialize({**settings, "feature_levels": entries})
        dropped = LoggerFactory.get_logger(
            unfeatured_name("dropped"), "dropped_feature"
        )
        library = LoggerFactory.get_logger(
            unfeatured_name("logging.dropped"), "dropped_feature"
        )
        try:
            LoggerFactory.initialize(settings)
            assert console_levels(dropped) == [logging.WARNING]

            LoggerFactory.initialize({**settings, "feature_levels": none})
            LoggerFactory.initialize(settings)

            for logger in (dropped, library):
                assert console_levels(logger) == [logging.INFO]
                assert [h.level for h in file_handlers(logger)] == [logging.INFO]
        finally:
            close_handlers_under(tmp_path)

    def test_new_entries_at_the_same_run_level_move_only_the_loggers_they_name(
        self, kept_levels
    ):
        """An added and a changed entry are taken; every other console stays.

        The kept one's and the plain one's consoles were set to another level by
        hand, which a sweep of all loggers would undo.
        """
        settings = {"enable_colors": False, "level": "INFO"}
        LoggerFactory.initialize(
            {**settings, "feature_levels": {"changed": "WARNING", "kept": "WARNING"}}
        )
        loggers = {
            feature: LoggerFactory.get_logger(unfeatured_name("same_level"), feature)
            for feature in ("added", "changed", "kept", None)
        }
        for feature in ("kept", None):
            console_handlers(loggers[feature])[0].setLevel(logging.CRITICAL)

        LoggerFactory.initialize(
            {
                **settings,
                "feature_levels": {
                    "added": "ERROR",
                    "changed": "DEBUG",
                    "kept": "WARNING",
                },
            }
        )

        assert {feature: console_levels(x) for feature, x in loggers.items()} == {
            "added": [logging.ERROR],
            "changed": [logging.DEBUG],
            "kept": [logging.CRITICAL],
            None: [logging.CRITICAL],
        }

    def test_a_new_entry_moves_the_log_file_when_debug_file_logging_is_off(
        self, kept_levels, tmp_path
    ):
        """An added and a changed entry's file takes the entry's level at once."""
        settings = {
            "enable_colors": False,
            "level": "INFO",
            "debug_file_logging": False,
            "output_file": str(tmp_path / "run.log"),
        }
        LoggerFactory.initialize({**settings, "feature_levels": {"changed": "WARNING"}})
        loggers = {
            feature: LoggerFactory.get_logger(unfeatured_name("same_level"), feature)
            for feature in ("added", "changed", None)
        }

        LoggerFactory.initialize(
            {**settings, "feature_levels": {"added": "ERROR", "changed": "DEBUG"}}
        )

        try:
            levels = {
                feature: [handler.level for handler in file_handlers(logger)]
                for feature, logger in loggers.items()
            }
            assert levels == {
                "added": [logging.ERROR],
                "changed": [logging.DEBUG],
                None: [logging.INFO],
            }
        finally:
            close_handlers_under(tmp_path, *loggers.values())

    def test_new_entries_leave_a_quiet_console_quiet_until_its_end(self, kept_levels):
        """An entry that arrives while quiet_console runs is taken at its end."""
        settings = {"enable_colors": False, "level": "INFO"}
        LoggerFactory.initialize(settings)
        logger = LoggerFactory.get_logger(unfeatured_name("quiet_entry"), "quiet_entry")

        with LoggerFactory.quiet_console(logging.ERROR):
            LoggerFactory.initialize(
                {**settings, "feature_levels": {"quiet_entry": "DEBUG"}}
            )
            inside = console_levels(logger)

        assert (inside, console_levels(logger)) == ([logging.ERROR], [logging.DEBUG])

    @pytest.mark.parametrize("owner_level", [None, logging.CRITICAL])
    @pytest.mark.parametrize("run_level", ["INFO", "TRACE"])
    @pytest.mark.parametrize("entry", [None, "WARNING"])
    def test_a_trace_entry_that_goes_leaves_the_logger_to_the_run_or_its_owner(
        self, kept_levels, tmp_path, run_level, owner_level, entry
    ):
        """The TRACE of a dropped or changed entry is undone at the same run level.

        The logger goes to the run's TRACE or back to DEBUG with its log file; one
        its owner had raised above DEBUG goes back to the owner's level.
        """
        settings = {
            "enable_colors": False,
            "level": run_level,
            "output_file": str(tmp_path / "run.log"),
        }
        LoggerFactory.initialize(
            {**settings, "feature_levels": {"going_feature": "INFO"}}
        )
        logger = LoggerFactory.get_logger(unfeatured_name("going"), "going_feature")
        try:
            [file_handler] = file_handlers(logger)
            if owner_level is not None:
                logger.setLevel(owner_level)
            LoggerFactory.initialize(
                {**settings, "feature_levels": {"going_feature": "TRACE"}}
            )
            assert (logger.level, file_handler.level) == (TRACE, TRACE)

            LoggerFactory.initialize(
                {
                    **settings,
                    "feature_levels": {"going_feature": entry} if entry else {},
                }
            )

            of_the_run = TRACE if run_level == "TRACE" else logging.DEBUG
            assert logger.level == (owner_level or of_the_run)
            assert file_handler.level == of_the_run
            assert console_levels(logger) == [
                logging.getLevelName(entry or run_level),
            ]
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize("debug_file_logging", [True, False])
    def test_a_library_logger_asked_for_again_with_a_feature_moves_its_file_too(
        self, kept_levels, tmp_path, debug_file_logging
    ):
        """Its log file takes the entry's DEBUG with its console, below the run's."""
        LoggerFactory.initialize(
            {
                "level": "WARNING",
                "enable_colors": False,
                "debug_file_logging": debug_file_logging,
                "output_file": str(tmp_path / "run.log"),
                "feature_levels": {"asked_again_feature": "DEBUG"},
            }
        )
        name = unfeatured_name("logging.asked_again")
        logger = logging.getLogger(name)
        try:
            [file_handler] = file_handlers(logger)
            assert file_handler.level == logging.WARNING

            LoggerFactory.get_logger(name, "asked_again_feature")

            assert console_levels(logger) == [logging.DEBUG]
            assert file_handler.level == logging.DEBUG
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize("passed, given", [("DEBUG", "INFO"), ("INFO", "DEBUG")])
    @pytest.mark.parametrize("asked", ["new", "again"])
    def test_a_library_loggers_file_takes_the_feature_its_console_takes(
        self, kept_levels, tmp_path, passed, given, asked
    ):
        """Both the passed feature and the one of the logger's name have an entry.

        The passed one sets the console when the logger is asked for, and the
        name's one at the level walk: the log file goes with it each time.
        """
        entries = {"passed_feature": passed, "given_feature": given}
        LoggerFactory.initialize(
            {
                "level": "WARNING",
                "enable_colors": False,
                "output_file": str(tmp_path / "run.log"),
                "feature_levels": entries,
            }
        )
        name = unfeatured_name("logging.two_features")
        register_module_feature(name, "given_feature")
        if asked == "again":
            logging.getLogger(name)
        logger = LoggerFactory.get_logger(name, "passed_feature")
        try:
            [file_handler] = file_handlers(logger)
            assert console_levels(logger) == [logging.getLevelName(passed)]
            assert file_handler.level == logging.getLevelName(passed)

            LoggerFactory.update_all_feature_levels(entries)

            assert console_levels(logger) == [logging.getLevelName(given)]
            assert file_handler.level == logging.getLevelName(given)
        finally:
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize("walk", LEVEL_WALKS)
    def test_a_logger_made_during_the_level_walk_leaves_the_walk_whole(
        self, kept_levels, monkeypatch, walk
    ):
        """A logger another thread makes while the levels change stops nothing.

        The walk looks up a configured logger's feature; the lookup makes a
        new logger, as a server thread would at that moment. The walk ends
        without an error and the configured logger takes its new level. It has
        let logging's lock go by then: a walk that held it while it moves the
        loggers would keep every other thread from making one.
        """
        LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})
        logger = LoggerFactory.get_feature_logger(
            unfeatured_name("relevel_walk_probe"), "relevel_walk_feature"
        )
        made_name = unfeatured_name("made_during_walk")
        detect_feature = feature_registry.detect_feature
        lock_held_at_the_lookup = []

        def detect_and_make_a_logger(name):
            if name == logger.name:
                lock_held_at_the_lookup.append(logging._lock._is_owned())
            if made_name not in logging.Logger.manager.loggerDict:
                logging.Logger.manager.getLogger(made_name)
            return detect_feature(name)

        monkeypatch.setattr(
            feature_registry, "detect_feature", detect_and_make_a_logger
        )
        try:
            walk({"relevel_walk_feature": "WARNING"})

            assert made_name in logging.Logger.manager.loggerDict
            assert console_levels(logger) == [logging.WARNING]
            assert lock_held_at_the_lookup
            assert not any(lock_held_at_the_lookup)
        finally:
            logging.Logger.manager.loggerDict.pop(made_name, None)

    @pytest.mark.parametrize("walk", LEVEL_WALKS)
    def test_the_level_walk_copies_the_logger_table_under_the_logging_lock(
        self, kept_levels, monkeypatch, walk
    ):
        """The walk reads the logger table only while it holds the logging lock.

        The logging module adds a logger to the table under that lock, so a
        read under it never sees the table change size. The table itself stays
        in place: each entry the walk asks about notes whether the lock is held.
        """
        LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})
        parent = unfeatured_name("relevel_lock_probe")
        child = LoggerFactory.get_feature_logger(
            f"{parent}.child", "relevel_lock_feature"
        )
        real_placeholder = logging.PlaceHolder
        table = logging.Logger.manager.loggerDict
        lock_held_at_each_entry = []

        class NotesTheLock(type):
            """Stand in for PlaceHolder: note the lock when asked about an entry."""

            def __instancecheck__(cls, entry):
                lock_held_at_each_entry.append(logging._lock._is_owned())
                return isinstance(entry, real_placeholder)

            def __call__(cls, logger):
                return real_placeholder(logger)

        monkeypatch.setattr(logging, "PlaceHolder", NotesTheLock("Noted", (), {}))
        entries = len(table)

        walk({"relevel_lock_feature": "WARNING"})

        monkeypatch.undo()
        assert len(lock_held_at_each_entry) >= entries
        assert all(lock_held_at_each_entry)
        assert console_levels(child) == [logging.WARNING]
        assert type(table[parent]) is real_placeholder
        assert child.parent is logging.root

    def test_the_level_walk_makes_no_logger_of_a_placeholder(self, kept_levels):
        """A parent name nobody asked a logger for stays a placeholder.

        logging keeps one for each missing parent of a dotted name. The child,
        a logger the factory configured, still takes the new level.
        """
        LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})
        parent = unfeatured_name("relevel_placeholder")
        child = LoggerFactory.get_feature_logger(
            f"{parent}.child", "relevel_placeholder_feature"
        )
        table = logging.Logger.manager.loggerDict
        assert isinstance(table[parent], logging.PlaceHolder)

        LoggerFactory.update_all_feature_levels(
            {"relevel_placeholder_feature": "WARNING"}
        )

        assert isinstance(table[parent], logging.PlaceHolder)
        assert console_levels(child) == [logging.WARNING]

    def test_the_level_walk_still_configures_a_logger_made_past_the_factory(
        self, kept_levels
    ):
        """A logger made before the factory took getLogger over gets a console.

        The walk configures it, unlike a placeholder, at the run's level.
        """
        LoggerFactory.initialize({"level": "ERROR", "enable_colors": False})
        logger = logging.Logger.manager.getLogger(unfeatured_name("relevel_unpatched"))
        assert logger.handlers == []

        LoggerFactory.update_all_feature_levels({"relevel_other_feature": "WARNING"})

        assert console_levels(logger) == [logging.ERROR]

    @pytest.mark.parametrize("level", ["ERROR", "TRACE"])
    @pytest.mark.parametrize("own", ["console", "file"])
    def test_a_level_walk_leaves_the_handlers_a_loggers_owner_made(
        self, kept_levels, tmp_path, own, level
    ):
        """A test case's console and file handlers keep the levels it gave them.

        The first logger's owner replaced the factory's handlers with its own,
        as a test case does: the walk leaves that logger's level alone too. The
        second logger's owner added its handler to the factory's console, which
        takes the new level. debug_file_logging is off, so the factory's own
        file handlers would follow the entry.
        """
        LoggerFactory.initialize(
            {"level": "INFO", "enable_colors": False, "debug_file_logging": False}
        )
        replaced = LoggerFactory.get_feature_logger(
            unfeatured_name("relevel_owner_replaced"), "relevel_owner_feature"
        )
        added = LoggerFactory.get_feature_logger(
            unfeatured_name("relevel_owner_added"), "relevel_owner_feature"
        )
        own_handlers = [
            (
                logging.StreamHandler(io.StringIO())
                if own == "console"
                else logging.FileHandler(tmp_path / f"{index}.log")
            )
            for index in range(2)
        ]
        for handler in own_handlers:
            handler.setLevel(logging.DEBUG)
        factory_console = console_handlers(added)[0]
        replaced.handlers.clear()
        replaced.setLevel(logging.DEBUG)
        replaced.addHandler(own_handlers[0])
        added.addHandler(own_handlers[1])
        try:
            LoggerFactory.update_all_feature_levels({"relevel_owner_feature": level})

            assert [handler.level for handler in own_handlers] == [logging.DEBUG] * 2
            assert replaced.level == logging.DEBUG
            assert factory_console.level == logging.getLevelName(level)
        finally:
            close_handlers_under(tmp_path, replaced, added)

    @pytest.fixture
    def gone_log_file(self, tmp_path, kept_levels):
        """Configure a log file, remove its folder, and return the file's path.

        The factory holds a log file until it is released or replaced, so a
        folder removed before that leaves it naming a file no logger can open.
        """
        log_file = tmp_path / "gone" / "run.log"
        log_file.parent.mkdir()
        LoggerFactory.initialize({"enable_colors": False, "output_file": str(log_file)})
        shutil.rmtree(log_file.parent)
        yield log_file
        LoggerFactory.disable_statistics()
        close_handlers_under(tmp_path)

    def test_a_logger_made_once_the_log_folder_is_gone_warns_and_has_no_file(
        self, gone_log_file, root_warnings, tmp_path
    ):
        """logging.getLogger returns the logger, on its console alone."""
        name = unfeatured_name("gone_folder_probe")

        logger = logging.getLogger(name)
        again = logging.getLogger(name)

        try:
            assert again is logger
            assert len(console_levels(logger)) == 1
            assert file_handlers(logger) == []
            (warning,) = [m for m in root_warnings.messages if name in m]
            assert str(gone_log_file) in warning
            assert "No such file or directory" in warning
            assert "made earlier write to it is lost too if it was deleted" in warning
            assert not gone_log_file.parent.exists()
        finally:
            close_handlers_under(tmp_path, logger)

    def test_the_gone_folder_warning_does_not_raise_once_the_roots_file_is_closed(
        self, gone_log_file, root_warnings, tmp_path, capsys
    ):
        """logging.config closes the root's handlers and may leave them in place.

        The warning then makes the root's file handler open the missing file
        again: that failure goes to stderr, and the logger is returned.
        """
        for handler in file_handlers(logging.getLogger()):
            handler.close()
        name = unfeatured_name("gone_folder_closed_root")

        logger = logging.getLogger(name)

        try:
            assert logging.getLogger(name) is logger
            assert file_handlers(logger) == []
            assert len([m for m in root_warnings.messages if name in m]) == 1
            reported = capsys.readouterr().err
            assert reported.count("--- Logging error ---") == 1
            assert "FileNotFoundError" in reported
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_root_handler_that_asks_for_the_warnings_logger_gets_it(
        self, gone_log_file, tmp_path
    ):
        """The logger is marked before the warning, which so comes only once."""
        name = unfeatured_name("gone_folder_asked_again")
        warnings = []

        class AskingHandler(logging.Handler):
            """Ask for the logger that the record names."""

            def emit(self, record):
                if name in record.getMessage():
                    warnings.append(record.getMessage())
                    logging.getLogger(name)

        asking = AskingHandler()
        logging.getLogger().addHandler(asking)
        try:
            logger = logging.getLogger(name)

            assert len(warnings) == 1
            assert len(console_levels(logger)) == 1
        finally:
            logging.getLogger().removeHandler(asking)
            close_handlers_under(tmp_path, logging.getLogger(name))

    def test_the_gone_folder_warning_adds_no_handler_to_a_bare_root(
        self, gone_log_file, tmp_path, capsys
    ):
        """A root logger without a handler gets none: the warning is on stderr."""
        root = logging.getLogger()
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            handler.close()
        name = unfeatured_name("gone_folder_bare_root")

        logger = logging.getLogger(name)

        try:
            assert root.handlers == []
            assert name in capsys.readouterr().err
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_logger_made_without_its_log_file_gets_it_once_the_folder_is_back(
        self, gone_log_file, root_warnings, tmp_path
    ):
        """Asking for the logger again gives it the file, with no new warning."""
        name = unfeatured_name("gone_folder_back")
        logger = logging.getLogger(name)
        gone_log_file.parent.mkdir()
        try:
            assert logging.getLogger(name) is logger
            assert logging.getLogger(name) is logger
            logger.warning("the folder is back")

            assert gone_log_file.read_text().count("the folder is back") == 1
            assert len([m for m in root_warnings.messages if name in m]) == 1
        finally:
            close_handlers_under(tmp_path, logger)

    def test_two_threads_that_ask_for_a_skipped_logger_give_it_its_file_once(
        self, gone_log_file, monkeypatch, tmp_path
    ):
        """Both have opened the file before either gives the logger its handler."""
        name = unfeatured_name("gone_folder_two_threads")
        logger = logging.getLogger(name)
        gone_log_file.parent.mkdir()
        both_opened = threading.Barrier(2)
        opened = []
        raised = []
        lock_held_at_each_read = []

        class HandlersThatNoteTheLock(list):
            """A logger's handlers, noting whether a reader holds logging's lock."""

            def __iter__(self):
                lock_held_at_each_read.append(logging._lock._is_owned())
                return super().__iter__()

        real_init = logging.FileHandler.__init__

        def init_that_meets_the_other(handler, *args, **kwargs):
            real_init(handler, *args, **kwargs)
            opened.append(handler)
            both_opened.wait(timeout=10)

        def ask():
            try:
                logging.getLogger(name)
            except Exception as error:
                raised.append(error)

        logger.handlers = HandlersThatNoteTheLock(logger.handlers)
        monkeypatch.setattr(logging.FileHandler, "__init__", init_that_meets_the_other)
        askers = [threading.Thread(target=ask, daemon=True) for _ in range(2)]
        try:
            for asker in askers:
                asker.start()
            for asker in askers:
                asker.join(timeout=30)

            assert not any(asker.is_alive() for asker in askers)
            assert raised == []
            (kept,) = file_handlers(logger)
            assert [handler for handler in opened if handler.stream] == [kept]
            assert len(opened) == 2
            assert any(lock_held_at_each_read)
            logger.warning("written once")
            assert gone_log_file.read_text().count("written once") == 1
        finally:
            both_opened.abort()
            close_handlers_under(tmp_path, logger)

    @pytest.mark.parametrize("asked", ["skipped", "new"])
    @pytest.mark.parametrize("moment", ["after the open", "before the add"])
    @pytest.mark.parametrize("change", ["moved", "released"])
    def test_a_log_file_changed_while_a_logger_opens_it_is_not_kept(
        self, gone_log_file, monkeypatch, tmp_path, change, moment, asked
    ):
        """The change's own pass over the loggers finds no handler to replace."""
        new_file = tmp_path / "next.log"
        name = unfeatured_name("changed_while_opened")
        if asked == "skipped":
            logging.getLogger(name)
        gone_log_file.parent.mkdir()
        opened = []
        real_init = logging.FileHandler.__init__
        real_add = logging.Logger.addHandler

        def change_the_file():
            if change == "moved":
                LoggerFactory.initialize(
                    {"enable_colors": False, "output_file": str(new_file)}
                )
            else:
                LoggerFactory.release_output_file(gone_log_file)

        def init(handler, *args, **kwargs):
            real_init(handler, *args, **kwargs)
            opened.append(handler)
            if len(opened) == 1 and moment == "after the open":
                change_the_file()

        def add(logger, handler):
            if opened == [handler] and moment == "before the add":
                change_the_file()
            real_add(logger, handler)

        monkeypatch.setattr(logging.FileHandler, "__init__", init)
        monkeypatch.setattr(logging.Logger, "addHandler", add)
        logger = logging.getLogger(name)
        try:
            assert Path(opened[0].baseFilename) == gone_log_file
            assert opened[0].stream is None
            assert [Path(h.baseFilename) for h in file_handlers(logger)] == (
                [new_file] if change == "moved" else []
            )
            logger.warning("after the change")
            assert "after the change" not in gone_log_file.read_text()
        finally:
            close_handlers_under(tmp_path, logger)

    @pytest.mark.parametrize("asked", ["skipped", "new"])
    @pytest.mark.parametrize("first, last", [("plain", "traced"), ("traced", "plain")])
    def test_of_two_requests_that_open_the_file_the_more_verbose_level_stays(
        self, gone_log_file, monkeypatch, tmp_path, first, last, asked
    ):
        """Both opened it; the first to add its handler may not know the feature."""
        LoggerFactory.initialize({"feature_levels": {"trace_probe": "TRACE"}})
        name = unfeatured_name("two_levels")
        if asked == "skipped":
            logging.getLogger(name)
        gone_log_file.parent.mkdir()
        opened = {"plain": threading.Event(), "traced": threading.Event()}
        first_is_done = threading.Event()
        handlers = {}
        real_init = logging.FileHandler.__init__

        def init_that_keeps_the_order(handler, *args, **kwargs):
            real_init(handler, *args, **kwargs)
            asker = threading.current_thread().name
            handlers[asker] = handler
            opened[asker].set()
            (opened[last] if asker == first else first_is_done).wait(timeout=10)

        def ask():
            if threading.current_thread().name == "plain":
                logging.getLogger(name)
            else:
                opened["plain"].wait(timeout=10)
                LoggerFactory.get_feature_logger(name, "trace_probe")
            if threading.current_thread().name == first:
                first_is_done.set()

        monkeypatch.setattr(logging.FileHandler, "__init__", init_that_keeps_the_order)
        askers = [
            threading.Thread(target=ask, name=asker, daemon=True) for asker in opened
        ]
        for asker in askers:
            asker.start()
        for asker in askers:
            asker.join(timeout=30)
        logger = logging.Logger.manager.loggerDict[name]
        try:
            assert not any(asker.is_alive() for asker in askers)
            assert file_handlers(logger) == [handlers[first]]
            assert handlers[last].stream is None
            assert handlers[first].level == TRACE
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_logger_that_got_its_log_file_back_is_no_longer_skipped(
        self, gone_log_file, tmp_path
    ):
        """A later failure to open that same file is raised for it again."""
        name = unfeatured_name("gone_folder_unmarked")
        logger = logging.getLogger(name)
        gone_log_file.parent.mkdir()
        try:
            logging.getLogger(name)
            (handler,) = file_handlers(logger)
            logger.removeHandler(handler)
            handler.close()
            shutil.rmtree(gone_log_file.parent)

            with pytest.raises(FileNotFoundError):
                LoggerFactory.enable_statistics({"enabled": True})
        finally:
            LoggerFactory.disable_statistics()
            close_handlers_under(tmp_path, logger)

    def test_a_logger_skipped_for_one_log_file_is_not_skipped_for_another(
        self, gone_log_file, tmp_path
    ):
        """Only the file the logger was made without is left out silently.

        Disabled while the log file moves, the logger misses the move, so the
        next change of handlers meets it with another file that is missing.
        """
        name = unfeatured_name("gone_folder_missed_move")
        logger = logging.getLogger(name)
        other = tmp_path / "other" / "run.log"
        other.parent.mkdir()
        try:
            logger.disabled = True
            LoggerFactory.initialize(
                {"enable_colors": False, "output_file": str(other)}
            )
            logger.disabled = False
            shutil.rmtree(other.parent)

            with pytest.raises(FileNotFoundError):
                LoggerFactory.enable_statistics({"enabled": True})

            assert logging.getLogger(name) is logger
            assert file_handlers(logger) == []
        finally:
            LoggerFactory.disable_statistics()
            close_handlers_under(tmp_path, logger)

    def test_a_skipped_logger_is_returned_while_its_log_file_fails_otherwise(
        self, gone_log_file, root_warnings, tmp_path
    ):
        """The folder is back, but a folder has the file's place: nothing raises.

        Once that is out of the way, the logger gets its file.
        """
        name = unfeatured_name("gone_folder_blocked")
        logger = logging.getLogger(name)
        gone_log_file.mkdir(parents=True)
        try:
            assert logging.getLogger(name) is logger
            assert file_handlers(logger) == []

            gone_log_file.rmdir()
            logging.getLogger(name).warning("the file is free")

            assert "the file is free" in gone_log_file.read_text()
            assert len([m for m in root_warnings.messages if name in m]) == 1
        finally:
            close_handlers_under(tmp_path, logger)

    @pytest.mark.parametrize("change", ["disabled", "handlers replaced"])
    def test_a_skipped_logger_its_owner_took_over_gets_no_log_file_back(
        self, change, gone_log_file, tmp_path
    ):
        """As with every change of the log file, the factory leaves it alone."""
        name = unfeatured_name("gone_folder_taken_over")
        logger = logging.getLogger(name)
        if change == "disabled":
            logger.disabled = True
        else:
            logger.handlers = [RecordList()]
        kept = logger.handlers[:]
        gone_log_file.parent.mkdir()
        try:
            assert logging.getLogger(name) is logger

            assert logger.handlers == kept
        finally:
            logger.disabled = False
            close_handlers_under(tmp_path, logger)

    def test_a_line_on_a_closed_log_file_whose_folder_is_gone_goes_to_stderr(
        self, kept_levels, tmp_path, capsys
    ):
        """logging.shutdown closes the files; the next line opens them again."""
        log_file = tmp_path / "gone" / "run.log"
        log_file.parent.mkdir()
        LoggerFactory.initialize({"enable_colors": False, "output_file": str(log_file)})
        logger = LoggerFactory.get_logger(unfeatured_name("closed_then_gone"))
        try:
            for handler in file_handlers(logger) + file_handlers(logging.getLogger()):
                handler.close()
            shutil.rmtree(log_file.parent)
            capsys.readouterr()

            logger.warning("lost by the logger")
            logging.getLogger().warning("lost by the root")

            reported = capsys.readouterr().err
            assert reported.count("--- Logging error ---") == 2
            assert "FileNotFoundError" in reported
            assert "lost by the logger" in reported
            assert "lost by the root" in reported
            assert not log_file.parent.exists()
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_recursion_error_still_leaves_the_log_file_handler(
        self, kept_levels, tmp_path
    ):
        """As from logging's own handlers, it is not handed to handleError."""
        LoggerFactory.initialize(
            {"enable_colors": False, "output_file": str(tmp_path / "run.log")}
        )
        logger = LoggerFactory.get_logger(unfeatured_name("recursive_message"))

        class Recursive:
            """A message whose text recurses too deep."""

            def __str__(self):
                raise RecursionError("too deep")

        try:
            (handler,) = file_handlers(logger)
            with pytest.raises(RecursionError):
                handler.handle(logging.makeLogRecord({"msg": Recursive()}))
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_logger_is_made_once_a_relative_log_files_directory_is_gone(
        self, kept_levels, monkeypatch, capsys, tmp_path
    ):
        """The working directory the path was relative to is removed."""
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.chdir(work)
        LoggerFactory.initialize({"enable_colors": False, "output_file": "run.log"})
        name = unfeatured_name("gone_working_directory")
        shutil.rmtree(work)
        try:
            logger = LoggerFactory.get_logger(name)

            assert file_handlers(logger) == []
            warned = capsys.readouterr().out
            assert name in warned
            assert str(work / "run.log") in warned
        finally:
            monkeypatch.chdir(tmp_path)
            close_handlers_under(tmp_path, logging.Logger.manager.loggerDict[name])

    def test_a_relative_log_file_stays_where_it_was_configured(
        self, kept_levels, monkeypatch, tmp_path
    ):
        """A change of the working directory moves neither the file nor its name."""
        first, second = tmp_path / "first", tmp_path / "second"
        first.mkdir()
        second.mkdir()
        settings = {"enable_colors": False, "output_file": "run.log"}
        monkeypatch.chdir(first)
        LoggerFactory.initialize(settings)
        monkeypatch.chdir(second)
        logger = LoggerFactory.get_logger(unfeatured_name("moved_working_directory"))
        try:
            logger.warning("made after the change")

            assert "made after the change" in (first / "run.log").read_text()
            assert list(second.iterdir()) == []
            assert settings == {"enable_colors": False, "output_file": "run.log"}

            LoggerFactory.release_output_file("run.log")
            assert len(file_handlers(logger)) == 1
            LoggerFactory.release_output_file(first / "run.log")
            assert file_handlers(logger) == []
        finally:
            close_handlers_under(tmp_path, logger)

    def test_a_relative_log_file_set_by_a_later_call_stays_there_too(
        self, kept_levels, monkeypatch, tmp_path
    ):
        """A run sets its log file in a later call than the factory's first."""
        first, second = tmp_path / "first", tmp_path / "second"
        first.mkdir()
        second.mkdir()
        LoggerFactory.initialize({"enable_colors": False})
        monkeypatch.chdir(first)
        LoggerFactory.initialize({"enable_colors": False, "output_file": "run.log"})
        monkeypatch.chdir(second)
        logger = LoggerFactory.get_logger(unfeatured_name("later_relative_path"))
        try:
            (handler,) = file_handlers(logger)

            assert Path(handler.baseFilename) == first / "run.log"
        finally:
            close_handlers_under(tmp_path, logger)

    def test_the_same_relative_log_file_set_again_stays_where_it_was(
        self, kept_levels, monkeypatch, tmp_path
    ):
        """It is no change of file, even once the working directory is gone."""
        first, second = tmp_path / "first", tmp_path / "second"
        first.mkdir()
        second.mkdir()
        settings = {"enable_colors": False, "output_file": "run.log"}
        monkeypatch.chdir(first)
        LoggerFactory.initialize(dict(settings))
        try:
            monkeypatch.chdir(second)
            LoggerFactory.initialize(dict(settings))
            shutil.rmtree(second)
            LoggerFactory.initialize(dict(settings))

            (handler,) = file_handlers(logging.getLogger())
            assert Path(handler.baseFilename) == first / "run.log"
        finally:
            monkeypatch.chdir(tmp_path)
            close_handlers_under(tmp_path)

    @pytest.mark.parametrize(
        "given_back", ["at once", "after another file", "after a release"]
    )
    def test_a_copy_of_the_stored_configuration_keeps_the_path_first_given(
        self, kept_levels, monkeypatch, tmp_path, given_back
    ):
        """The relative path, given once more, is then still no change of file."""
        first, second = tmp_path / "first", tmp_path / "second"
        first.mkdir()
        second.mkdir()
        settings = {"enable_colors": False, "output_file": "run.log"}
        monkeypatch.chdir(first)
        configuration = configuration_the_factory_keeps()
        LoggerFactory.initialize(dict(settings))
        try:
            stored = dict(configuration)
            assert "output_file" in stored
            if given_back == "after another file":
                LoggerFactory.initialize(
                    {"enable_colors": False, "output_file": str(tmp_path / "other.log")}
                )
            elif given_back == "after a release":
                LoggerFactory.release_output_file("run.log")
            LoggerFactory.initialize(dict(stored))
            monkeypatch.chdir(second)
            LoggerFactory.initialize(dict(settings))

            (handler,) = file_handlers(logging.getLogger())
            assert Path(handler.baseFilename) == first / "run.log"
        finally:
            close_handlers_under(tmp_path)

    def test_a_copy_of_the_stored_configuration_may_name_another_file(
        self, kept_levels, monkeypatch, tmp_path
    ):
        """What the copy holds of the path first given is not that file's."""
        first, second = tmp_path / "first", tmp_path / "second"
        first.mkdir()
        second.mkdir()
        monkeypatch.chdir(first)
        configuration = configuration_the_factory_keeps()
        LoggerFactory.initialize({"enable_colors": False, "output_file": "run.log"})
        assert "output_file" in configuration
        LoggerFactory.initialize({**configuration, "output_file": "other.log"})
        monkeypatch.chdir(second)
        logger = LoggerFactory.get_logger(unfeatured_name("copied_settings"))
        try:
            (handler,) = file_handlers(logger)
            assert Path(handler.baseFilename) == first / "other.log"
        finally:
            close_handlers_under(tmp_path, logger)

    @pytest.mark.parametrize("kind", [str, Path])
    def test_the_log_files_absolute_path_replaces_the_relative_one_given(
        self, kept_levels, monkeypatch, tmp_path, kind
    ):
        """It moves nothing itself; the relative path then names a file here."""
        first, second = tmp_path / "first", tmp_path / "second"
        first.mkdir()
        second.mkdir()
        settings = {"enable_colors": False, "output_file": "run.log"}
        monkeypatch.chdir(first)
        LoggerFactory.initialize(dict(settings))
        try:
            before = file_handlers(logging.getLogger())
            LoggerFactory.initialize(
                {**settings, "output_file": kind(first / "run.log")}
            )
            assert file_handlers(logging.getLogger()) == before

            monkeypatch.chdir(second)
            LoggerFactory.initialize(dict(settings))
            (handler,) = file_handlers(logging.getLogger())
            assert Path(handler.baseFilename) == second / "run.log"
        finally:
            close_handlers_under(tmp_path)

    def test_a_relative_log_file_set_after_another_is_taken_from_here(
        self, kept_levels, monkeypatch, tmp_path
    ):
        """Once the factory left it, the same path names a file here again."""
        first, second = tmp_path / "first", tmp_path / "second"
        first.mkdir()
        second.mkdir()
        settings = {"enable_colors": False, "output_file": "run.log"}
        monkeypatch.chdir(first)
        LoggerFactory.initialize(dict(settings))
        try:
            LoggerFactory.initialize(
                {"enable_colors": False, "output_file": str(tmp_path / "other.log")}
            )
            monkeypatch.chdir(second)
            LoggerFactory.initialize(dict(settings))
            (handler,) = file_handlers(logging.getLogger())
            assert Path(handler.baseFilename) == second / "run.log"

            LoggerFactory.release_output_file("run.log")
            monkeypatch.chdir(first)
            LoggerFactory.initialize(dict(settings))
            (handler,) = file_handlers(logging.getLogger())
            assert Path(handler.baseFilename) == first / "run.log"
        finally:
            close_handlers_under(tmp_path)

    def test_a_logger_made_without_its_log_file_takes_the_next_one(
        self, gone_log_file, tmp_path
    ):
        """Only the missing file is left out: statistics and a later file reach it."""
        LoggerFactory.enable_statistics({"enabled": True})
        logger = LoggerFactory.get_logger(unfeatured_name("gone_folder_later"))
        later = tmp_path / "later.log"
        try:
            assert shared_handlers(logger)

            LoggerFactory.initialize(
                {"enable_colors": False, "output_file": str(later)}
            )
            logger.warning("on the later file")

            assert "on the later file" in later.read_text()
        finally:
            LoggerFactory.disable_statistics()
            close_handlers_under(tmp_path, logger)

    def test_a_logger_without_its_log_file_stops_no_later_handler_change(
        self, gone_log_file, root_warnings, tmp_path
    ):
        """Turning statistics on and undoing a failed file move both go through.

        Each goes over every logger with the configured file, the one made
        without it included: it stays without it, with no second warning, and
        the loggers after it get their handlers.
        """
        first, second = (
            LoggerFactory.get_logger(unfeatured_name("gone_folder_between"))
            for _ in range(2)
        )
        not_a_file = tmp_path / "a folder"
        not_a_file.mkdir()
        try:
            LoggerFactory.enable_statistics({"enabled": True})

            assert shared_handlers(first)
            assert shared_handlers(second)

            with pytest.raises(IsADirectoryError):
                LoggerFactory.initialize(
                    {"enable_colors": False, "output_file": str(not_a_file)}
                )

            for logger in (first, second):
                assert file_handlers(logger) == []
                assert len([m for m in root_warnings.messages if logger.name in m]) == 1
        finally:
            LoggerFactory.disable_statistics()
            close_handlers_under(tmp_path, first, second)

    def test_a_logger_whose_log_file_fails_to_open_otherwise_is_not_made(
        self, kept_levels, tmp_path
    ):
        """Only a missing folder is skipped: a folder at the file's path raises."""
        log_file = tmp_path / "run.log"
        LoggerFactory.initialize({"enable_colors": False, "output_file": str(log_file)})
        log_file.unlink()
        log_file.mkdir()
        name = unfeatured_name("taken_log_path")
        try:
            with pytest.raises(IsADirectoryError):
                LoggerFactory.get_logger(name)
        finally:
            close_handlers_under(tmp_path, logging.Logger.manager.loggerDict[name])


@pytest.fixture
def kept_streams():
    """Give every console handler back the stream it had before the test.

    A console_to block that does not restore its handlers would leave those of
    every logger in the process, other tests' included, on its own stream.
    """
    loggers = [logging.getLogger()] + [
        logger
        for logger in list(logging.Logger.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
    ]
    streams = {
        handler: handler.stream
        for logger in loggers
        for handler in console_handlers(logger)
    }
    yield
    for handler, stream in streams.items():
        handler.stream = stream


class ClosedAfterTheCheck(io.TextIOWrapper):
    """Once armed, close right after the next ``closed`` check answers False."""

    armed = False

    @property
    def closed(self):
        """Answer for the moment before the close."""
        answer = super().closed
        if self.armed:
            self.armed = False
            self.buffer.close()
        return answer


class BrokenPipeOnceArmed(io.StringIO):
    """An open stream whose flush raises a broken pipe while it is armed."""

    armed = False

    def flush(self):
        """Raise while armed."""
        if self.armed:
            raise BrokenPipeError("the reader is gone")
        super().flush()


class CountingFlushes(io.StringIO):
    """A stream that counts its flushes."""

    flushes = 0

    def flush(self):
        """Count the flush."""
        self.flushes += 1
        super().flush()


def logger_made_on(stream, prefix, monkeypatch):
    """Return a new factory logger whose console handler was made on ``stream``."""
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", stream)
        return LoggerFactory.get_logger(unfeatured_name(prefix))


def test_console_to_sends_old_and_new_loggers_to_the_stream(capsys, tmp_path):
    """Inside console_to, loggers made before it and in it both write to its stream."""
    before = LoggerFactory.get_logger(f"stream_probe_before_{uuid.uuid4().hex}")
    stream = io.StringIO()
    inside = None
    try:
        with LoggerFactory.console_to(stream):
            inside = LoggerFactory.get_logger(f"stream_probe_inside_{uuid.uuid4().hex}")
            before.error("line from the earlier logger")
            inside.error("line from the later logger")

        out = capsys.readouterr().out
        assert "line from the earlier logger" in stream.getvalue()
        assert "line from the later logger" in stream.getvalue()
        assert "line from the earlier logger" not in out
        assert "line from the later logger" not in out
    finally:
        close_handlers_under(tmp_path, *[x for x in (before, inside) if x])


def test_after_console_to_loggers_write_to_stdout_again(capsys, tmp_path):
    """Once console_to exits, both loggers write to stdout and not to the stream.

    The end of the block flushes the stream once, however many handlers left it.
    """
    before = LoggerFactory.get_logger(f"stream_probe_before_{uuid.uuid4().hex}")
    stream = CountingFlushes()
    inside = None
    try:
        with LoggerFactory.console_to(stream):
            inside = LoggerFactory.get_logger(f"stream_probe_inside_{uuid.uuid4().hex}")
            stream.flushes = 0
        assert stream.flushes == 1
        before.error("earlier logger after the block")
        inside.error("later logger after the block")

        out = capsys.readouterr().out
        assert "earlier logger after the block" in out
        assert "later logger after the block" in out
        assert stream.getvalue() == ""
    finally:
        close_handlers_under(tmp_path, *[x for x in (before, inside) if x])


def test_console_to_moves_a_handler_whose_stream_was_closed(monkeypatch, tmp_path):
    """A console handler bound to a stream closed since is re-pointed, raising nothing.

    The closed stream is a text wrapper over bytes, as an in-process CLI
    runner's stdout is: flushing it once closed raises, where a closed
    ``StringIO`` would not.
    """
    gone = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", gone)
    logger = LoggerFactory.get_logger(f"stream_probe_closed_{uuid.uuid4().hex}")
    gone.close()
    stream = io.StringIO()
    try:
        with LoggerFactory.console_to(stream):
            logger.error("line after the old stream closed")

        assert "line after the old stream closed" in stream.getvalue()
    finally:
        close_handlers_under(tmp_path, logger)


def test_a_logger_made_with_no_stdout_logs_on_stdout_once_it_is_back(
    capsys, monkeypatch, tmp_path
):
    """A logger made while stdout is None writes to stderr, then to stdout once back.

    With no stream to take, the console handler starts on stderr; the first
    record logged once stdout is back reaches stdout.
    """
    while_none = f"line while there is no stdout {uuid.uuid4().hex}"
    marker = f"line once stdout is back {uuid.uuid4().hex}"
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", None)
        logger = LoggerFactory.get_logger(unfeatured_name("no_stdout_probe"))
    try:
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdout", None)
            logger.error(while_none)
        logger.error(marker)

        captured = capsys.readouterr()
        assert captured.err.count(while_none) == 1
        assert captured.out.count(marker) == 1
        assert marker not in captured.err
    finally:
        close_handlers_under(tmp_path, logger)


def test_a_logger_made_in_console_to_logs_again_once_its_missing_stdout_is_back(
    capsys, monkeypatch, tmp_path
):
    """A logger made in a console_to block that ends with no stdout is not lost.

    While there is no stdout its records go to stderr, as those of a logger
    made with no stdout do; the first one logged once stdout is back reaches
    stdout.
    """
    while_none = f"line after the block, with no stdout {uuid.uuid4().hex}"
    marker = f"line once stdout is back {uuid.uuid4().hex}"
    name = unfeatured_name("no_stdout_after_block_probe")
    stream = io.StringIO()
    try:
        with monkeypatch.context() as patched:
            with LoggerFactory.console_to(stream):
                logger = LoggerFactory.get_logger(name)
                patched.setattr(sys, "stdout", None)
            logger.error(while_none)
        logger.error(marker)

        captured = capsys.readouterr()
        assert "--- Logging error ---" not in captured.err
        assert captured.err.count(while_none) == 1
        assert captured.out.count(marker) == 1
        assert marker not in captured.err
        assert stream.getvalue() == ""
    finally:
        close_handlers_under(tmp_path, logging.getLogger(name))


def test_a_logger_made_in_console_to_waits_for_stdout_when_stderr_is_missing_too(
    capsys, monkeypatch, tmp_path
):
    """With neither stdout nor stderr at the block's end, records wait for stdout.

    A record logged before stdout is back is lost and raises nothing; the
    first one logged once it is back reaches stdout.
    """
    lost = f"line with no console at all {uuid.uuid4().hex}"
    marker = f"line once stdout is back {uuid.uuid4().hex}"
    name = unfeatured_name("no_console_after_block_probe")
    stream = io.StringIO()
    try:
        with monkeypatch.context() as patched:
            with LoggerFactory.console_to(stream):
                logger = LoggerFactory.get_logger(name)
                patched.setattr(sys, "stdout", None)
                patched.setattr(sys, "stderr", None)
            logger.error(lost)
        logger.error(marker)

        captured = capsys.readouterr()
        assert captured.err == ""
        assert lost not in captured.out
        assert captured.out.count(marker) == 1
        assert stream.getvalue() == ""
    finally:
        close_handlers_under(tmp_path, logging.getLogger(name))


def test_a_flush_raises_nothing_when_its_stream_closes_after_the_check(
    monkeypatch, tmp_path
):
    """A flush whose stream is closed just after it was found open raises nothing.

    The stream's owner closes it, as another thread ending an in-process CLI
    run would, so the handler's lock cannot keep the close out.
    """
    stream = ClosedAfterTheCheck(io.BytesIO(), encoding="utf-8")
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", stream)
        logger = LoggerFactory.get_logger(unfeatured_name("flush_close_probe"))
    try:
        (handler,) = console_handlers(logger)
        assert handler.stream is stream
        stream.armed = True

        handler.flush()

        assert not stream.armed
        assert stream.closed
    finally:
        close_handlers_under(tmp_path, logger)


def test_a_flush_still_raises_the_error_of_a_stream_that_is_open(monkeypatch, tmp_path):
    """Only a closed stream's error is dropped: an open stream's reaches the caller."""

    class FailingFlush(io.StringIO):
        """An open stream whose flush raises the class a closed one would."""

        def flush(self):
            raise ValueError("the open stream cannot flush")

    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", FailingFlush())
        logger = LoggerFactory.get_logger(unfeatured_name("flush_open_probe"))
    try:
        (handler,) = console_handlers(logger)

        with pytest.raises(ValueError, match="the open stream cannot flush"):
            handler.flush()
    finally:
        close_handlers_under(tmp_path, logger)


def test_a_flush_raises_nothing_when_console_to_ends_in_another_thread(
    monkeypatch, tmp_path
):
    """A flush that races the end of another thread's console_to block raises nothing.

    The handler was made on a stream that is closed now, as a finished
    in-process CLI run's output is, and another thread's ``console_to`` block
    points it at the block's stream. That block ends, putting the closed
    stream back, at the moment the flush asks whether the handler's stream is
    closed: the flush must reach the block's stream, not the closed one.
    """
    gone = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", gone)
        logger = LoggerFactory.get_logger(unfeatured_name("flush_race_probe"))
    gone.close()
    (handler,) = console_handlers(logger)
    in_block = threading.Event()
    end_block = threading.Event()
    # Set once the block has ended, or waits for the handler's lock to end
    settled = threading.Event()
    settled_in_time = []
    flushed_by = []

    class BlockStream(io.StringIO):
        """The block's stream: once armed, its next ``closed`` check ends the block."""

        armed = False

        @property
        def closed(self):
            if self.armed:
                self.armed = False
                end_block.set()
                settled_in_time.append(settled.wait(timeout=5))
            return super().closed

        def flush(self):
            flushed_by.append(threading.current_thread())
            super().flush()

    class NotingLock:
        """The handler's lock, noting when the block's thread finds it taken."""

        def __init__(self, lock):
            self.lock = lock

        def acquire(self):
            if threading.current_thread() is block:
                if self.lock.acquire(blocking=False):
                    return
                settled.set()
            self.lock.acquire()

        def release(self):
            self.lock.release()

        # From Python 3.13 the logging module takes the lock with "with"
        def __enter__(self):
            self.acquire()

        def __exit__(self, *exc_info):
            self.release()

    sink = BlockStream()

    def run_block():
        with LoggerFactory.console_to(sink):
            in_block.set()
            end_block.wait(timeout=5)
        settled.set()

    block = threading.Thread(target=run_block)
    monkeypatch.setattr(handler, "lock", NotingLock(handler.lock))
    block.start()
    try:
        assert in_block.wait(timeout=5)
        assert handler.stream is sink
        sink.armed = True

        handler.flush()

        block.join(timeout=5)
        assert not block.is_alive()
        assert settled_in_time == [True]
        # The end of the block flushes the block's stream too, from its own thread
        assert flushed_by.count(threading.current_thread()) == 1
        assert handler.stream is gone
    finally:
        end_block.set()
        block.join(timeout=5)
        close_handlers_under(tmp_path, logger)


def test_console_to_runs_its_block_when_an_old_stream_closes_as_it_starts(
    monkeypatch, tmp_path
):
    """A stream closed between console_to's check and its flush stops nothing."""
    own = ClosedAfterTheCheck(io.BytesIO(), encoding="utf-8")
    logger = logger_made_on(own, "closing_start_probe", monkeypatch)
    sink = io.StringIO()
    try:
        (handler,) = console_handlers(logger)
        own.armed = True

        with LoggerFactory.console_to(sink):
            logger.error("line inside the block")

        assert not own.armed
        assert own.closed
        assert "line inside the block" in sink.getvalue()
        assert handler.stream is own
    finally:
        close_handlers_under(tmp_path, logger)


def test_console_to_gives_every_stream_back_when_its_own_closes_as_it_ends(
    kept_streams, monkeypatch, tmp_path
):
    """A block's stream closed as the block ends leaves no handler on it."""
    first_own, last_own = io.StringIO(), io.StringIO()
    first = logger_made_on(first_own, "closing_end_first", monkeypatch)
    last = logger_made_on(last_own, "closing_end_last", monkeypatch)
    name = unfeatured_name("closing_end_inside")
    sink = ClosedAfterTheCheck(io.BytesIO(), encoding="utf-8")
    try:
        with LoggerFactory.console_to(sink):
            inside = LoggerFactory.get_logger(name)
            sink.armed = True

        assert not sink.armed
        assert sink.closed
        streams = [console_handlers(x)[0].stream for x in (first, last, inside)]
        assert streams == [first_own, last_own, sys.stdout]
    finally:
        sink.armed = False
        close_handlers_under(tmp_path, first, last, logging.getLogger(name))


def test_console_to_raises_an_open_streams_error_once_every_stream_is_back(
    kept_streams, monkeypatch, tmp_path
):
    """The block's open stream fails to flush at the end: raised, all moved first."""
    first_own, last_own = io.StringIO(), io.StringIO()
    first = logger_made_on(first_own, "broken_end_first", monkeypatch)
    last = logger_made_on(last_own, "broken_end_last", monkeypatch)
    name = unfeatured_name("broken_end_inside")
    sink = BrokenPipeOnceArmed()
    try:
        with pytest.raises(BrokenPipeError, match="the reader is gone"):
            with LoggerFactory.console_to(sink):
                inside = LoggerFactory.get_logger(name)
                sink.armed = True

        streams = [console_handlers(x)[0].stream for x in (first, last, inside)]
        assert streams == [first_own, last_own, sys.stdout]
    finally:
        sink.armed = False
        close_handlers_under(tmp_path, first, last, logging.getLogger(name))


def test_console_to_gives_every_stream_back_when_an_open_one_fails_at_its_start(
    kept_streams, monkeypatch, tmp_path
):
    """A handler's open stream fails to flush at the start: raised, none is moved.

    The block does not run, and the failing handler, the one before it and the
    one after it are all on their own streams.
    """
    first_own, broken, last_own = io.StringIO(), BrokenPipeOnceArmed(), io.StringIO()
    first = logger_made_on(first_own, "broken_start_first", monkeypatch)
    middle = logger_made_on(broken, "broken_start_middle", monkeypatch)
    last = logger_made_on(last_own, "broken_start_last", monkeypatch)
    ran = []
    broken.armed = True
    try:
        with pytest.raises(BrokenPipeError, match="the reader is gone"):
            with LoggerFactory.console_to(io.StringIO()):
                ran.append(True)

        assert ran == []
        streams = [console_handlers(x)[0].stream for x in (first, middle, last)]
        assert streams == [first_own, broken, last_own]
    finally:
        broken.armed = False
        close_handlers_under(tmp_path, first, middle, last)


def test_console_to_restores_a_handler_made_inside_it_and_off_its_logger_at_its_end(
    capsys, tmp_path
):
    """A new logger's handler, taken off and put back after the block, is on stdout."""
    name = unfeatured_name("detached_probe")
    marker = f"line after the block {uuid.uuid4().hex}"
    sink = io.StringIO()
    try:
        with LoggerFactory.console_to(sink):
            logger = LoggerFactory.get_logger(name)
            (handler,) = console_handlers(logger)
            logger.removeHandler(handler)
        logger.addHandler(handler)
        logger.error(marker)

        assert sink.getvalue() == ""
        assert capsys.readouterr().out.count(marker) == 1
    finally:
        close_handlers_under(tmp_path, logging.getLogger(name))


def test_console_to_keeps_no_handler_alive_that_was_dropped_inside_it(tmp_path):
    """A console handler made and dropped inside the block is freed inside it."""
    name = unfeatured_name("dropped_probe")
    try:
        with LoggerFactory.console_to(io.StringIO()):
            logger = LoggerFactory.get_logger(name)
            dropped = weakref.ref(console_handlers(logger)[0])
            close_handlers_under(tmp_path, logger)
            gc.collect()

            assert dropped() is None
    finally:
        close_handlers_under(tmp_path, logging.getLogger(name))
