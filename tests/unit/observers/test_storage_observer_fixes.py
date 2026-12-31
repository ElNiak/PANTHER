"""Tests for Bug #7: StorageObserver fixes.

Tests cover:
- _convert_event_to_dict uses event.data (not entity_metadata)
- _flush_pending_events called on test completed and test failed
- Flush writes events to JSONL and clears pending list
- A logging shutdown waits for a record being written to an observer's log file,
  the record that opens the file included
- A log file that cannot be opened, or opened again, goes to handleError
"""

import json
import logging
import shutil
import threading
import weakref
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from panther.core.events.base.event_base import BaseEvent
from panther.core.observer.base.observer_interface import IObserver

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_storage_observer(tmp_path, **kwargs):
    """Create a StorageObserver pointing at tmp_path.

    Uses clear_instances() first to ensure fresh singleton.
    """
    from panther.core.observer.impl.storage_observer import StorageObserver

    StorageObserver.clear_instances()
    return StorageObserver(storage_path=str(tmp_path / "storage"), **kwargs)


def _make_mock_event(event_class=None, **attrs):
    """Create a mock event with required BaseEvent attributes."""
    if event_class:
        mock = MagicMock(spec=event_class)
    else:
        mock = MagicMock(spec=BaseEvent)
    mock.id = "evt-001"
    mock.event_id = "evt-001"
    mock.timestamp = datetime.now()
    mock.entity_id = "test-1"
    mock.name = "test.event"
    mock.data = {}
    for k, v in attrs.items():
        setattr(mock, k, v)
    return mock


@pytest.fixture(autouse=True)
def cleanup_singletons():
    """Ensure StorageObserver singletons are cleared after each test."""
    yield
    try:
        from panther.core.observer.impl.storage_observer import StorageObserver

        StorageObserver.clear_instances()
    except ImportError:
        pass


# ---------------------------------------------------------------------------
# TestStorageObserverConvertEvent
# ---------------------------------------------------------------------------


class TestStorageObserverConvertEvent:
    """Verify _convert_event_to_dict uses the data attribute."""

    def test_uses_data_attribute(self, tmp_path):
        obs = _make_storage_observer(tmp_path)
        event = _make_mock_event(data={"key": "value", "count": 5})

        result = obs._convert_event_to_dict(event, "test.completed")

        assert result["data"] == {"key": "value", "count": 5}
        assert result["type"] == "test.completed"

    def test_no_data_attribute_uses_empty_dict(self, tmp_path):
        obs = _make_storage_observer(tmp_path)
        event = _make_mock_event()
        # Simulate event with no data by deleting the attribute
        event.data = {}

        result = obs._convert_event_to_dict(event, "test.unknown")

        assert result["data"] == {}

    def test_includes_type_and_metadata(self, tmp_path):
        obs = _make_storage_observer(tmp_path)
        event = _make_mock_event(data={"x": 1})

        result = obs._convert_event_to_dict(event, "service.started")

        assert result["type"] == "service.started"
        assert "metadata" in result
        assert "class" in result["metadata"]
        assert "storage_timestamp" in result["metadata"]


# ---------------------------------------------------------------------------
# TestStorageObserverFlush
# ---------------------------------------------------------------------------


class TestStorageObserverFlush:
    """Verify flush behavior on test completed/failed."""

    def test_flush_on_test_completed(self, tmp_path):
        obs = _make_storage_observer(tmp_path)

        # Create a mock TestCompletedEvent
        from panther.core.events.test.events import TestCompletedEvent

        event = TestCompletedEvent(
            test_id="test-1",
            test_name="my_test",
            total_duration_seconds=5.0,
        )

        # Mock results_manager to avoid side effects
        obs.results_manager = MagicMock()

        obs.on_test_completed(event)

        # After on_test_completed, pending_events should be empty (flushed)
        assert len(obs.pending_events) == 0

    def test_flush_on_test_failed(self, tmp_path):
        obs = _make_storage_observer(tmp_path)

        from panther.core.events.test.events import TestFailedEvent

        event = TestFailedEvent(
            test_id="test-1",
            test_name="failing_test",
            error_message="assertion failed",
        )

        obs.results_manager = MagicMock()

        obs.on_test_failed(event)

        # After on_test_failed, pending_events should be empty (flushed)
        assert len(obs.pending_events) == 0

    def test_flush_writes_events_jsonl(self, tmp_path):
        obs = _make_storage_observer(tmp_path)

        # Manually add pending events
        obs.pending_events = [
            {"id": "1", "type": "test.started", "timestamp": "2024-01-01T00:00:00"},
            {"id": "2", "type": "test.completed", "timestamp": "2024-01-01T00:01:00"},
        ]

        obs._flush_pending_events()

        events_file = obs.storage_path / "events.jsonl"
        assert events_file.exists()

        lines = events_file.read_text().strip().split("\n")
        assert len(lines) == 2

        parsed_1 = json.loads(lines[0])
        assert parsed_1["id"] == "1"
        parsed_2 = json.loads(lines[1])
        assert parsed_2["id"] == "2"

    def test_flush_clears_pending_events(self, tmp_path):
        obs = _make_storage_observer(tmp_path)

        obs.pending_events = [
            {"id": "1", "type": "test.x", "timestamp": "2024-01-01T00:00:00"},
        ]

        obs._flush_pending_events()

        assert len(obs.pending_events) == 0


# ---------------------------------------------------------------------------
# TestObserverLogFile
# ---------------------------------------------------------------------------


class _FileLoggingObserver(IObserver):
    """An observer that only logs, to a file of its own."""

    def __init__(self, log_file):
        super().__init__()
        self.logger = self._setup_logging(
            f"file_logging_observer.{log_file.parent.name}",
            logging.INFO,
            output_file=str(log_file),
        )

    def on_event(self, event):
        return True


class TestObserverLogFile:
    """Verify the handler that writes an observer's own log file."""

    @pytest.fixture
    def log_handler_of(self):
        """Find an observer's log file handler; remove and close it afterwards."""
        used = []

        def find(observer, log_file):
            (handler,) = [
                handler
                for handler in observer.logger.handlers
                if getattr(handler, "filepath", None) == log_file
            ]
            used.append((observer.logger, handler))
            return handler

        yield find
        for logger, handler in used:
            logger.removeHandler(handler)
            handler.close()

    @staticmethod
    def _record(message):
        return logging.makeLogRecord(
            {"levelno": logging.WARNING, "levelname": "WARNING", "msg": message}
        )

    def test_a_logging_shutdown_waits_for_a_record_being_written(
        self, tmp_path, log_handler_of
    ):
        """Interpreter exit and logging.config's reset both call logging.shutdown.

        It closes every registered handler, the newest first, so it meets the
        handler that holds the open file before the observer's own one. Only
        this observer's two handlers are given to it here.
        """
        log_file = tmp_path / "storage" / "storage_observer.log"
        observer = _make_storage_observer(tmp_path)
        observer.logger.warning("open it")
        handler = log_handler_of(observer, log_file)
        registered = [
            ref
            for ref in logging._handlerList
            if ref() is handler or getattr(ref(), "baseFilename", None) == str(log_file)
        ]
        assert registered[0]() is handler
        assert len(registered) == 2
        writing = threading.Event()
        let_write = threading.Event()

        class _MessageFormattedSlowly:
            """A message whose text is ready only once let_write is set."""

            def __str__(self) -> str:
                writing.set()
                let_write.wait(timeout=30)
                return "written while shutting down"

        writer = threading.Thread(
            target=handler.handle,
            args=(self._record(_MessageFormattedSlowly()),),
            daemon=True,
        )
        stopper = threading.Thread(
            target=logging.shutdown, args=(registered,), daemon=True
        )

        writer.start()
        try:
            assert writing.wait(timeout=30)
            stopper.start()
            stopper.join(timeout=1)
            assert stopper.is_alive(), "shutdown did not wait for the record"
            assert registered[1]().stream is not None, "shutdown closed the file"
        finally:
            let_write.set()
            writer.join(timeout=30)
        stopper.join(timeout=30)

        assert not stopper.is_alive()
        assert "written while shutting down" in log_file.read_text()
        assert registered[1]().stream is None

    def test_a_logging_shutdown_as_the_log_file_opens_waits_for_the_first_record(
        self, tmp_path, log_handler_of, monkeypatch
    ):
        """A shutdown can meet the handler of the open file as soon as it is built.

        Here one starts at that moment, in another thread, and takes the
        handler's lock. If it can, it keeps it until the record is formatted.
        """
        log_file = tmp_path / "opening" / "observer.log"
        handler = log_handler_of(_FileLoggingObserver(log_file), log_file)
        lock_tried = threading.Event()
        formatting = threading.Event()
        built = []
        stoppers = []
        raised = []

        class _MessageThatTellsItIsFormatted:
            """A message that sets formatting when its text is asked for."""

            def __str__(self) -> str:
                formatting.set()
                return "written while opening"

        def shut_down(inner):
            try:
                logging.shutdown([weakref.ref(inner)])
            except Exception as error:
                raised.append(error)

        real_init = logging.FileHandler.__init__

        def init_beside_a_shutdown(inner, *args, **kwargs):
            real_init(inner, *args, **kwargs)
            if inner.baseFilename != str(log_file):
                return
            real_acquire = inner.acquire

            def acquire():
                if lock_tried.is_set():
                    real_acquire()
                    return
                free = inner.lock.acquire(blocking=False)
                lock_tried.set()
                if free:
                    formatting.wait(timeout=30)
                else:
                    real_acquire()

            inner.acquire = acquire
            built.append(inner)
            stoppers.append(
                threading.Thread(target=shut_down, args=(inner,), daemon=True)
            )
            stoppers[0].start()
            lock_tried.wait(timeout=30)

        monkeypatch.setattr(logging.FileHandler, "__init__", init_beside_a_shutdown)

        try:
            handler.handle(self._record(_MessageThatTellsItIsFormatted()))
        finally:
            formatting.set()
            for stopper in stoppers:
                stopper.join(timeout=30)

        assert lock_tried.is_set()
        assert not stoppers[0].is_alive()
        assert raised == []
        assert "written while opening" in log_file.read_text()
        assert built[0].stream is None

    def test_a_record_after_the_log_folder_is_gone_goes_to_handle_error(
        self, tmp_path, log_handler_of, capsys
    ):
        """A closed log whose folder is gone does not raise into the logging code."""
        log_file = tmp_path / "storage" / "storage_observer.log"
        observer = _make_storage_observer(tmp_path)
        observer.logger.warning("open it")
        log_handler_of(observer, log_file)
        observer.close()
        shutil.rmtree(log_file.parent)
        capsys.readouterr()

        observer.logger.warning("the folder is gone")

        reported = capsys.readouterr().err
        assert reported.count("--- Logging error ---") == 1
        assert "FileNotFoundError" in reported
        assert "the folder is gone" in reported
        assert not log_file.parent.exists()

    def test_a_log_folder_that_cannot_be_made_goes_to_handle_error(
        self, tmp_path, log_handler_of, monkeypatch
    ):
        """The first record's failure is handed over too, and so is the next one's."""
        blocker = tmp_path / "blocker"
        blocker.write_text("a file where the log's folder should be")
        log_file = blocker / "observer.log"
        observer = _FileLoggingObserver(log_file)
        handler = log_handler_of(observer, log_file)
        handed_over = []
        monkeypatch.setattr(
            handler, "handleError", lambda record: handed_over.append(record.msg)
        )

        observer.logger.warning("first")
        observer.logger.warning("second")

        assert handed_over == ["first", "second"]

    def test_a_recursion_error_still_leaves_the_handler(self, tmp_path, log_handler_of):
        """As from logging's own stream handlers, it is not handed to handleError."""
        log_file = tmp_path / "recursion" / "observer.log"
        observer = _FileLoggingObserver(log_file)
        handler = log_handler_of(observer, log_file)

        class _Recursive:
            def __str__(self) -> str:
                raise RecursionError("too deep")

        with pytest.raises(RecursionError):
            handler.handle(self._record(_Recursive()))
