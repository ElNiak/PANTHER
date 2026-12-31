"""A test's storage observer writes its results and statistics at test teardown.

``ObserverManagementMixin.teardown_observers`` runs in the test run's finally
block. It finds the test's StorageObserver in the EventManager and calls
``flush_all`` before any observer is unregistered or closed: the results land in
``test_results_<timestamp>.json`` and the statistics in
``storage_statistics.json`` in the test's directory, and the recorded results
are then cleared. The events are sent through a real ``TestEventEmitter``, as a
test case sends them. The package conftest resets the EventManager, the
StorageObserver registry and the observer factory after each test.
"""

import json
import logging
from datetime import datetime

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.metrics.events import MetricCollectedEvent
from panther.core.events.service.events import ServiceErrorEvent
from panther.core.events.test import emitter as test_emitter
from panther.core.observer.factory import get_observer_factory
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin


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
        self.logger = logging.Logger(f"tests.storage_teardown.{test_name}")


class _Recorder(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _storage_only_config():
    config = GlobalConfig()
    config.observers.logger.enabled = False
    config.observers.metrics.enabled = False
    config.observers.storage.auto_backup = False
    return config


@pytest.fixture
def case(tmp_path):
    return _TestCaseObservers(
        _storage_only_config(), EventManager.get_instance(), "quic_handshake", tmp_path
    )


def _run(case, failed=False):
    """Send a test's events as a test case does, then tear its observers down."""
    case.setup_observers()
    emitter = test_emitter.TestEventEmitter(case.event_manager, case.test_name)
    emitter.emit_execution_started(steps=["pre_commands", "wait", "post_commands"])
    if failed:
        emitter.emit_failed(error_message="server exited", error_type="TestError")
    else:
        emitter.emit_completed(total_duration_seconds=1.5)
    case.teardown_observers()


def _results_file(test_dir):
    files = sorted(test_dir.glob("test_results_*.json"))
    assert len(files) == 1, files
    return json.loads(files[0].read_text())


def test_teardown_writes_the_test_results(case, tmp_path):
    _run(case)

    exported = _results_file(tmp_path)
    assert [(r["test_name"], r["result"]) for r in exported["results"]] == [
        ("quic_handshake", True)
    ]
    assert exported["summary"]["successful"] == 1
    assert exported["summary"]["failed"] == 0


def test_the_exported_result_carries_the_tests_duration(case, tmp_path):
    _run(case)

    exported = _results_file(tmp_path)
    assert exported["results"][0]["data"]["duration"] == 1.5


def test_a_failed_test_is_exported_as_a_failure(case, tmp_path):
    _run(case, failed=True)

    exported = _results_file(tmp_path)
    assert [(r["test_name"], r["result"]) for r in exported["results"]] == [
        ("quic_handshake", False)
    ]
    assert exported["summary"]["failed"] == 1


def test_a_result_holding_a_datetime_is_exported_whole(case, tmp_path):
    # A value json cannot write by itself is written as its text, so the
    # export holds every result instead of stopping part-way through the file
    case.setup_observers()
    observer = case.event_manager.get_registered_observer(
        "test_storage_quic_handshake"
    )[0]
    observer.results_manager.aggregator.add_result(
        {
            "test_name": "quic_handshake",
            "result": True,
            "data": {"finished_at": datetime(2026, 1, 2, 3, 4, 5)},
        }
    )
    case.teardown_observers()

    exported = _results_file(tmp_path)
    assert exported["results"][0]["data"]["finished_at"] == "2026-01-02 03:04:05"
    assert exported["summary"]["total_tests"] == 1


def test_teardown_writes_the_storage_statistics(case, tmp_path):
    _run(case)

    statistics = json.loads((tmp_path / "storage_statistics.json").read_text())
    assert statistics["events_by_type"] == {"test.started": 1, "test.completed": 1}
    assert statistics["results_manager_stats"] == {
        "by_test": {"quic_handshake": 1},
        "by_category": {"default": {"success": 1, "failure": 0}},
    }
    events_bytes = sum(path.stat().st_size for path in tmp_path.glob("*.jsonl"))
    assert statistics["storage_size"] == events_bytes > 0


def test_the_statistics_count_the_flushed_events_by_category(case, tmp_path):
    _run(case)

    statistics = json.loads((tmp_path / "storage_statistics.json").read_text())
    assert statistics["category_counts"]["test_results"] == 2
    assert statistics["category_counts"]["error_events"] == 0


def test_the_flush_clears_the_recorded_results(case):
    case.setup_observers()
    registered = case.event_manager.get_registered_observer(
        "test_storage_quic_handshake"
    )
    observer = registered[0]
    emitter = test_emitter.TestEventEmitter(case.event_manager, case.test_name)
    emitter.emit_completed(total_duration_seconds=1.5)
    assert observer.results_manager.get_summary()["total_tests"] == 1

    case.teardown_observers()

    assert observer.results_manager.get_summary()["total_tests"] == 0
    assert observer.results_manager.get_category_stats() == {}


def test_a_failing_flush_does_not_stop_the_teardown(case, monkeypatch):
    recorder = _Recorder()
    case.logger.addHandler(recorder)
    case.setup_observers()
    registered = case.event_manager.get_registered_observer(
        "test_storage_quic_handshake"
    )

    def broken_flush():
        raise OSError("disk full")

    monkeypatch.setattr(registered[0], "flush_all", broken_flush)

    case.teardown_observers()

    assert case.registered_observers == []
    warnings = [
        r.getMessage() for r in recorder.records if r.levelno == logging.WARNING
    ]
    assert warnings == ["Failed to flush the test's storage observer: disk full"]


def test_the_flush_comes_before_any_observer_is_closed(tmp_path, monkeypatch):
    config = _storage_only_config()
    config.observers.logger.enabled = True
    case = _TestCaseObservers(
        config, EventManager.get_instance(), "quic_handshake", tmp_path
    )
    case.setup_observers()
    storage = case.event_manager.get_registered_observer("test_storage_quic_handshake")[
        0
    ]
    logger_observer = get_observer_factory().get_observer("test_logger_quic_handshake")
    assert logger_observer is not None
    calls = []
    flush, close = storage.flush_all, logger_observer.close

    def recorded_flush():
        calls.append("flush")
        flush()

    def recorded_close():
        calls.append("close")
        close()

    monkeypatch.setattr(storage, "flush_all", recorded_flush)
    monkeypatch.setattr(logger_observer, "close", recorded_close)

    case.teardown_observers()

    assert calls == ["flush", "close"]


def test_no_storage_observer_means_no_flush(tmp_path):
    config = _storage_only_config()
    config.observers.storage.enabled = False
    case = _TestCaseObservers(
        config, EventManager.get_instance(), "quic_handshake", tmp_path
    )
    recorder = _Recorder()
    case.logger.addHandler(recorder)

    _run(case)

    assert list(tmp_path.glob("test_results_*")) == []
    assert not (tmp_path / "storage_statistics.json").exists()
    assert [r for r in recorder.records if r.levelno >= logging.WARNING] == []


def test_the_flush_stores_each_error_and_metric_once(case, tmp_path):
    # The store path writes an error or a metric to its file at once; the flush
    # at teardown must not write it there again.
    case.setup_observers()
    for index in range(3):
        case.event_manager.notify(
            ServiceErrorEvent(
                service_id=f"server-{index}",
                service_name="picoquic_server",
                error_message=f"server exited ({index})",
                error_type="TestError",
            )
        )
    case.event_manager.notify(
        MetricCollectedEvent(
            metric_name="handshake_ms", metric_type="gauge", value=12.5
        )
    )
    case.teardown_observers()

    errors = (tmp_path / "error_events.jsonl").read_text().splitlines()
    metrics = (tmp_path / "performance_metrics.jsonl").read_text().splitlines()
    assert len(errors) == 3
    assert len(metrics) == 1
