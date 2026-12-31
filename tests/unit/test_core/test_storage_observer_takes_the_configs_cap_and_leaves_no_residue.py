"""A StorageObserver takes the caps its config takes and leaves no residue.

StorageObserverConfig decides which max_storage_size values a StorageObserver
built directly accepts, and the observer keeps the config's reading of the
value. A refused cap, storage_format or keyword, a construction that fails
for another reason, and a copy leave the registry of per-path observers as it
was, and a construction that fails once its logger is set up leaves no
handler for its storage_observer.log. close() closes the observer's
storage_observer.log: an event the closed observer handles leaves it closed, a
failure to close it again leaves the event's outcome, a record logged directly
opens it again, a close waits for a record being written, and a construction
at the path in use ends the closed state. A test case's teardown closes it. A
construction at a path in use that passes other values logs a warning naming
them and no argument it did not pass, one at a path still being built waits
for it, and one with no path registers and writes under the same default
path. Arguments after the storage path are keyword-only, the format takes the
config's spellings, and each path has a logger of its own. The package
conftest resets the EventManager and the observer factory after each test.
"""

import copy
import hashlib
import inspect
import itertools
import logging
import threading
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import psutil
import pytest
from pydantic import ValidationError

from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.observer import StorageFormat, StorageObserverConfig
from panther.core.events.test import emitter as test_emitter
from panther.core.events.test import events as test_events
from panther.core.exceptions.fast_fail import ResourceExhaustionException
from panther.core.observer.impl import storage_observer as storage_observer_module
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin
from panther.core.utils.feature_registry import feature_registry

# Accepted and refused caps, text and floats included
CAPS = [
    None,
    0,
    1,
    1024,
    100.0,
    "100",
    " 100 ",
    b"100",
    Decimal("100"),
    -1,
    True,
    False,
    1.5,
    float("nan"),
    float("inf"),
    "abc",
    "1e3",
    Decimal("1.5"),
]


def _handlers_under(root: Path) -> list:
    """Return (logger, handler) for each handler that writes a file under root."""
    loggers = [logging.getLogger()] + [
        logger
        for logger in logging.root.manager.loggerDict.values()
        if isinstance(logger, logging.Logger)
    ]
    found = []
    for logger in loggers:
        for handler in logger.handlers:
            path = getattr(handler, "filepath", None) or getattr(
                handler, "baseFilename", None
            )
            if path is not None and Path(path).resolve().is_relative_to(root.resolve()):
                found.append((logger, handler))
    return found


@pytest.fixture(autouse=True)
def no_observer_left(tmp_path):
    """Start from an empty registry; leave it empty and no handler under tmp_path."""
    StorageObserver.clear_instances()
    yield
    StorageObserver.clear_instances()
    for logger, handler in _handlers_under(tmp_path):
        logger.removeHandler(handler)
        handler.close()


@pytest.mark.parametrize("cap", CAPS)
def test_the_observer_takes_a_cap_exactly_when_the_config_does(tmp_path, cap):
    try:
        expected = StorageObserverConfig(max_storage_size=cap).max_storage_size
    except ValidationError:
        with pytest.raises(ValueError, match="max_storage_size"):
            StorageObserver(
                storage_path=str(tmp_path / "storage"), max_storage_size=cap
            )
        assert StorageObserver.get_instance_count() == 0
    else:
        observer = StorageObserver(
            storage_path=str(tmp_path / "storage"), max_storage_size=cap
        )
        assert observer.max_storage_size == expected
        assert type(observer.max_storage_size) is type(expected)


@pytest.mark.parametrize("cap", [100.0, "100", " 100 ", b"100", Decimal("100")])
def test_a_cap_the_config_reads_as_a_whole_number_is_kept_as_that_int(tmp_path, cap):
    observer = StorageObserver(
        storage_path=str(tmp_path / "storage"), max_storage_size=cap
    )

    assert observer.max_storage_size == 100
    assert type(observer.max_storage_size) is int


@pytest.mark.parametrize(
    "cap", [1.5, float("nan"), float("inf"), "1e3", Decimal("1.5"), "abc"]
)
def test_a_cap_that_is_not_a_whole_number_is_refused(tmp_path, cap):
    with pytest.raises(ValueError, match="max_storage_size"):
        StorageObserver(storage_path=str(tmp_path / "storage"), max_storage_size=cap)

    assert StorageObserver.get_instance_count() == 0


@pytest.mark.parametrize(
    "refused",
    [
        {"max_storage_size": -1},
        {"max_storage_size": float("nan")},
        {"storage_format": "xml"},
    ],
)
def test_a_refused_argument_raises_at_a_new_path_and_at_one_in_use(tmp_path, refused):
    in_use = str(tmp_path / "in_use")
    observer = StorageObserver(storage_path=in_use, max_storage_size=10)

    for path in (str(tmp_path / "new"), in_use):
        with pytest.raises(ValueError):
            StorageObserver(storage_path=path, **refused)
        assert StorageObserver.get_instance_count() == 1

    assert not (tmp_path / "new").exists()
    assert StorageObserver(storage_path=in_use) is observer
    assert observer.max_storage_size == 10
    assert observer.storage_format == "json"


def test_an_unknown_keyword_raises_at_a_new_path_and_at_one_in_use(tmp_path):
    in_use = str(tmp_path / "in_use")
    observer = StorageObserver(storage_path=in_use, max_storage_size=10)

    for path in (str(tmp_path / "new"), in_use):
        with pytest.raises(TypeError):
            StorageObserver(storage_path=path, max_storge_size=5)
        assert StorageObserver.get_instance_count() == 1

    assert not (tmp_path / "new").exists()
    assert StorageObserver(storage_path=in_use) is observer
    assert observer.max_storage_size == 10
    later = StorageObserver(storage_path=str(tmp_path / "new"), max_storage_size=5)
    assert later.max_storage_size == 5
    assert StorageObserver.get_instance_count() == 2


def test_a_construction_that_fails_later_leaves_the_registry_as_it_was(tmp_path):
    a_file = tmp_path / "a_file"
    a_file.write_text("")

    with pytest.raises(FileExistsError):
        StorageObserver(storage_path=str(a_file))

    assert StorageObserver.get_instance_count() == 0


class _OneSecondPerCall:
    """Stand-in for the module's datetime: each now() is one second later."""

    _seconds = itertools.count()

    @classmethod
    def now(cls) -> datetime:
        return datetime(2030, 1, 1, 0, 0, next(cls._seconds))


class _FixedClock:
    """Stand-in for the module's datetime: each now() is the same second."""

    @staticmethod
    def now() -> datetime:
        return datetime(2030, 1, 1, 0, 0, 0)


def test_a_failed_construction_removes_its_entry_under_the_key_it_registered(
    tmp_path, monkeypatch
):
    # With no storage_path, the default path registered is a file here
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(storage_observer_module, "datetime", _FixedClock)
    taken = tmp_path / "outputs" / "2030-01-01_00-00-00" / "storage"
    taken.parent.mkdir(parents=True)
    taken.write_text("")

    with pytest.raises(FileExistsError):
        StorageObserver()

    assert StorageObserver.get_instance_count() == 0


def test_a_construction_with_no_path_writes_under_the_path_it_registered(
    tmp_path, monkeypatch
):
    # A second boundary between registering and building changes nothing
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(storage_observer_module, "datetime", _OneSecondPerCall)
    _OneSecondPerCall._seconds = itertools.count()

    observer = StorageObserver()

    assert observer.storage_path.resolve() == (
        tmp_path / "outputs" / "2030-01-01_00-00-00" / "storage"
    )
    assert StorageObserver(storage_path=str(observer.storage_path)) is observer
    assert StorageObserver.get_instance_count() == 1


def _storage_log(observer: StorageObserver) -> str:
    """Return what the observer's storage_observer.log holds, or nothing."""
    log_file = observer.storage_path / "storage_observer.log"
    return log_file.read_text() if log_file.exists() else ""


def test_a_reuse_with_other_values_logs_a_warning_naming_them(tmp_path):
    path = str(tmp_path / "storage")
    observer = StorageObserver(storage_path=path, backup_interval=3600)

    reused = StorageObserver(
        storage_path=path, storage_format="csv", backup_interval=60
    )

    assert reused is observer
    assert observer.storage_format == "json"
    assert observer.backup_interval == 3600
    warnings = [
        line for line in _storage_log(observer).splitlines() if "WARNING" in line
    ]
    assert len(warnings) == 1
    assert "storage_format" in warnings[0]
    assert "backup_interval" in warnings[0]
    assert "batch_size" not in warnings[0]


def test_a_reuse_with_the_same_values_logs_no_warning(tmp_path):
    path = str(tmp_path / "storage")
    observer = StorageObserver(
        storage_path=path,
        max_storage_size=100,
        event_type_filters=["test.", "experiment."],
        storage_format="json",
    )

    reused = StorageObserver(
        storage_path=path,
        max_storage_size="100",
        event_type_filters=["experiment.", "test."],
        storage_format=StorageFormat.JSON,
        batch_size=100,
    )

    assert reused is observer
    assert "WARNING" not in _storage_log(observer)


def test_a_reuse_that_passes_only_the_path_logs_no_warning(tmp_path):
    # The observer in use holds values other than the defaults, which a reuse
    # that does not pass them leaves unread
    path = str(tmp_path / "storage")
    observer = StorageObserver(storage_path=path, max_storage_size=10, batch_size=50)

    reused = StorageObserver(storage_path=path)

    assert reused is observer
    log = _storage_log(observer)
    assert "StorageObserver initialized" in log
    assert "WARNING" not in log


def test_a_reuse_warning_names_the_passed_argument_and_no_other(tmp_path):
    path = str(tmp_path / "storage")
    observer = StorageObserver(storage_path=path, max_storage_size=10, batch_size=50)

    reused = StorageObserver(storage_path=path, backup_interval=60)

    assert reused is observer
    warnings = [
        line for line in _storage_log(observer).splitlines() if "WARNING" in line
    ]
    assert len(warnings) == 1
    assert "backup_interval=60 (in use: 3600)" in warnings[0]
    assert "max_storage_size=" not in warnings[0]
    assert "batch_size=" not in warnings[0]


def test_the_arguments_after_the_storage_path_are_keyword_only():
    parameters = list(inspect.signature(StorageObserver.__init__).parameters.values())

    assert [parameter.name for parameter in parameters[:2]] == ["self", "storage_path"]
    assert parameters[2:]
    assert all(
        parameter.kind is inspect.Parameter.KEYWORD_ONLY for parameter in parameters[2:]
    )
    with pytest.raises(TypeError):
        StorageObserver("storage", True)
    assert StorageObserver.get_instance_count() == 0


@pytest.mark.parametrize(
    ("spelling", "kept"),
    [("JSON", "json"), ("Csv", "csv"), ("json", "json"), (StorageFormat.CSV, "csv")],
)
def test_the_observer_takes_the_configs_spellings_of_the_format(
    tmp_path, spelling, kept
):
    config_reading = StorageObserverConfig(storage_format=spelling).storage_format
    assert StorageFormat(config_reading).value == kept

    observer = StorageObserver(
        storage_path=str(tmp_path / "storage"), storage_format=spelling
    )

    assert observer.storage_format == kept


def test_each_path_has_a_logger_named_by_a_full_digest_of_the_path(tmp_path):
    first = StorageObserver(storage_path=str(tmp_path / "first"))
    second = StorageObserver(storage_path=str(tmp_path / "second"))

    for observer in (first, second):
        digest = hashlib.sha256(
            str(observer.storage_path.resolve()).encode()
        ).hexdigest()
        assert observer.logger.name == f"StorageObserver_{digest}"
        assert feature_registry.detect_feature(observer.logger.name) == "data_storage"
    assert first.logger is not second.logger


def test_a_construction_waits_for_one_still_being_built_at_its_path(
    tmp_path, monkeypatch
):
    # The first construction fails after a second one at the same path began:
    # the second neither builds the first's half-built observer nor loses its
    # own registry entry when the first one rolls back
    path = str(tmp_path / "storage")
    real_results_manager = storage_observer_module.ResultsManager
    first_inside = threading.Event()
    let_first_fail = threading.Event()
    calls = itertools.count()

    def results_manager(output_dir):
        if next(calls) == 0:
            first_inside.set()
            let_first_fail.wait(timeout=30)
            raise RuntimeError("first construction fails")
        return real_results_manager(output_dir=output_dir)

    monkeypatch.setattr(storage_observer_module, "ResultsManager", results_manager)
    outcomes = {}

    def construct(name):
        try:
            outcomes[name] = StorageObserver(storage_path=path)
        except RuntimeError as error:
            outcomes[name] = error

    first = threading.Thread(target=construct, args=("first",))
    second = threading.Thread(target=construct, args=("second",))
    first.start()
    assert first_inside.wait(timeout=30)
    second.start()
    # Give the second construction time to start before the first fails
    second.join(timeout=1)
    let_first_fail.set()
    first.join(timeout=30)
    second.join(timeout=30)

    assert isinstance(outcomes["first"], RuntimeError)
    observer = outcomes["second"]
    assert isinstance(observer, StorageObserver)
    assert StorageObserver.get_instance_count() == 1
    assert StorageObserver(storage_path=path) is observer


def test_a_construction_that_fails_after_its_logger_leaves_no_log_handler(
    tmp_path, monkeypatch
):
    # The first construction fails once its logger has a handler for the
    # path's storage_observer.log; the next one at the path writes each line
    # to that file once
    path = str(tmp_path / "storage")
    real_results_manager = storage_observer_module.ResultsManager
    calls = itertools.count()

    def results_manager(output_dir):
        if next(calls) == 0:
            raise RuntimeError("first construction fails")
        return real_results_manager(output_dir=output_dir)

    monkeypatch.setattr(storage_observer_module, "ResultsManager", results_manager)
    with pytest.raises(RuntimeError):
        StorageObserver(storage_path=path)

    observer = StorageObserver(storage_path=path)
    observer.logger.warning("one line")

    log_file = tmp_path / "storage" / "storage_observer.log"
    assert log_file.read_text().count("one line") == 1
    handlers = [handler for _, handler in _handlers_under(tmp_path)]
    assert len(handlers) == 1
    assert handlers[0] in observer.logger.handlers


@pytest.mark.parametrize("copier", [copy.copy, copy.deepcopy])
def test_a_copy_is_the_observer_itself_and_registers_nothing(tmp_path, copier):
    observer = StorageObserver(storage_path=str(tmp_path / "storage"))

    assert copier(observer) is observer
    assert StorageObserver.get_instance_count() == 1


def _held_open(path: Path) -> bool:
    """Tell whether this process holds the file open."""
    return path.resolve() in {
        Path(opened.path).resolve() for opened in psutil.Process().open_files()
    }


def test_close_closes_the_storage_log_and_a_later_record_opens_it_again(tmp_path):
    observer = StorageObserver(storage_path=str(tmp_path / "storage"))
    log_file = tmp_path / "storage" / "storage_observer.log"
    observer.logger.warning("before close")
    assert _held_open(log_file)

    observer.close()
    observer.close()

    assert not _held_open(log_file)
    observer.logger.warning("after close")
    assert "after close" in log_file.read_text()


def test_close_waits_for_a_record_being_written_to_the_storage_log(tmp_path):
    # One thread writes a record to storage_observer.log through the
    # observer's handler while another closes the observer: the close waits
    # until the record is written, then leaves the file closed
    observer = StorageObserver(storage_path=str(tmp_path))
    log_file = tmp_path / "storage_observer.log"
    observer.logger.warning("open it")
    (handler,) = [
        handler
        for handler in observer.logger.handlers
        if getattr(handler, "filepath", None) == log_file
    ]
    writing = threading.Event()
    let_write = threading.Event()

    class _MessageFormattedSlowly:
        """A message whose text is ready only once let_write is set."""

        def __str__(self) -> str:
            writing.set()
            let_write.wait(timeout=30)
            return "written while closing"

    record = logging.makeLogRecord(
        {
            "name": observer.logger.name,
            "levelno": logging.WARNING,
            "levelname": "WARNING",
            "msg": _MessageFormattedSlowly(),
        }
    )
    writer = threading.Thread(target=handler.handle, args=(record,), daemon=True)
    closer = threading.Thread(target=observer.close, daemon=True)

    writer.start()
    try:
        assert writing.wait(timeout=30)
        closer.start()
        closer.join(timeout=1)
        assert closer.is_alive(), "close() did not wait for the record"
    finally:
        let_write.set()
        writer.join(timeout=30)
    closer.join(timeout=30)

    assert not closer.is_alive()
    assert "written while closing" in log_file.read_text()
    assert not _held_open(log_file)


def _closed_observer_whose_log_fails_to_close(tmp_path, monkeypatch):
    """Return a closed observer at DEBUG whose log handler's close raises."""
    observer = StorageObserver(storage_path=str(tmp_path), log_level="DEBUG")
    observer.logger.info("open it")
    observer.close()
    (handler,) = [
        handler
        for handler in observer.logger.handlers
        if getattr(handler, "filepath", None) == tmp_path / "storage_observer.log"
    ]

    def full_disk():
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(handler, "close", full_disk)
    return observer


def test_a_failed_re_close_leaves_a_handled_events_outcome(tmp_path, monkeypatch):
    observer = _closed_observer_whose_log_fails_to_close(tmp_path, monkeypatch)

    handled = observer.on_event(
        test_events.TestFailedEvent(test_id="late", error_message="boom")
    )

    assert handled is True


def test_a_failed_re_close_leaves_the_disk_exhaustion_to_fast_fail(
    tmp_path, monkeypatch
):
    observer = _closed_observer_whose_log_fails_to_close(tmp_path, monkeypatch)

    def exhausted():
        raise ResourceExhaustionException("disk", "disk_space", 0.1, 0.5)

    monkeypatch.setattr(observer, "_check_disk_space", exhausted)

    with pytest.raises(ResourceExhaustionException):
        observer.on_event(
            test_events.TestFailedEvent(test_id="late", error_message="boom")
        )


class _TestCaseObservers(ObserverManagementMixin):
    """A test case's observer part, holding what setup and teardown read."""

    def __init__(self, global_config, event_manager, test_name, test_experiment_dir):
        super().__init__()
        self.global_config = global_config
        self.event_manager = event_manager
        self.test_name = test_name
        self.test_experiment_dir = test_experiment_dir
        self.log_level = "INFO"
        # A bare Logger: logging.getLogger goes through LoggerFactory
        self.logger = logging.Logger(f"tests.storage_close.{test_name}")


def test_a_closed_observer_leaves_its_log_closed_until_built_again_at_its_path(
    tmp_path,
):
    observer = StorageObserver(storage_path=str(tmp_path), log_level="DEBUG")
    log_file = tmp_path / "storage_observer.log"
    observer.close()

    observer.on_event(test_events.TestFailedEvent(test_id="late", error_message="boom"))

    assert not _held_open(log_file)
    assert "Result recorded: late -> fail" in log_file.read_text()

    assert StorageObserver(storage_path=str(tmp_path), log_level="DEBUG") is observer
    observer.on_event(
        test_events.TestFailedEvent(test_id="again", error_message="boom")
    )

    assert _held_open(log_file)
    assert "Result recorded: again -> fail" in log_file.read_text()


def test_a_test_teardown_leaves_the_storage_log_closed(tmp_path):
    config = GlobalConfig()
    config.observers.logger.enabled = False
    config.observers.metrics.enabled = False
    case = _TestCaseObservers(
        config, EventManager.get_instance(), "storage_close", tmp_path
    )
    log_file = tmp_path / "storage_observer.log"

    case.setup_observers()
    emitter = test_emitter.TestEventEmitter(case.event_manager, case.test_name)
    emitter.emit_execution_started(steps=["pre_commands"])
    emitter.emit_completed(total_duration_seconds=1.0)
    assert _held_open(log_file)

    case.teardown_observers()
    case.event_manager.cleanup_scoped_observers("test")

    assert not _held_open(log_file)
    assert "Data backup created" in log_file.read_text()


def test_a_failed_event_after_teardown_leaves_the_storage_log_closed(tmp_path):
    # As a test run that raises: its failed event comes after the teardown and
    # before the test scope's cleanup, with the storage observer at DEBUG
    config = GlobalConfig()
    config.observers.logger.enabled = False
    config.observers.metrics.enabled = False
    config.observers.storage.log_level = "DEBUG"
    case = _TestCaseObservers(
        config, EventManager.get_instance(), "storage_late", tmp_path
    )
    log_file = tmp_path / "storage_observer.log"

    case.setup_observers()
    emitter = test_emitter.TestEventEmitter(case.event_manager, case.test_name)
    emitter.emit_execution_started(steps=["pre_commands"])
    case.teardown_observers()
    assert not _held_open(log_file)

    emitter.emit_failed(error_message="boom", error_type="RuntimeError")

    assert not _held_open(log_file)
    assert "-> fail" in log_file.read_text()
    case.event_manager.cleanup_scoped_observers("test")
    assert not _held_open(log_file)
