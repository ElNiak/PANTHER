"""The storage observer stops storing events once its own files reach the cap.

observers.storage.max_storage_size caps the bytes the observer's own .jsonl
files may hold. Once they reach it, the observer logs one WARNING in its
``storage_observer.log`` and stores no further event; 0 or None means
unlimited. Other files in the test's directory do not count. The observer is
built through the test case's setup and fed as the EventManager feeds it; the
package conftest resets the EventManager, the StorageObserver registry and the
observer factory after each test.
"""

import logging

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.service.events import ServiceErrorEvent
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin

TEST_NAME = "quic_handshake"
EVENTS = 30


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
        self.logger = logging.Logger(f"tests.storage_size_cap.{test_name}")


def _storage_observer(tmp_path, max_storage_size):
    config = GlobalConfig()
    config.observers.logger.enabled = False
    config.observers.metrics.enabled = False
    config.observers.storage.auto_backup = False
    config.observers.storage.max_storage_size = max_storage_size
    case = _TestCaseObservers(config, EventManager.get_instance(), TEST_NAME, tmp_path)
    case.setup_observers()
    registered = case.event_manager.get_registered_observer(f"test_storage_{TEST_NAME}")
    return case, registered[0]


def _send_service_errors(observer):
    for index in range(EVENTS):
        observer.on_event(
            ServiceErrorEvent(
                service_id=f"svc-{index}",
                service_name="server",
                error_message=f"error number {index}",
                error_type="RuntimeError",
            )
        )


def _stored_lines(tmp_path):
    return (tmp_path / "error_events.jsonl").read_text().splitlines()


def _cap_warnings(tmp_path):
    log_text = (tmp_path / "storage_observer.log").read_text()
    return [line for line in log_text.splitlines() if "Storage cap reached" in line]


def _own_bytes(tmp_path):
    return sum(path.stat().st_size for path in tmp_path.glob("*.jsonl"))


def test_events_stop_once_the_cap_is_reached(tmp_path):
    case, observer = _storage_observer(tmp_path, 2000)

    _send_service_errors(observer)
    stored = _stored_lines(tmp_path)
    case.teardown_observers()

    line_bytes = max(len(line) + 1 for line in stored)
    assert 0 < len(stored) < EVENTS
    # The teardown's flush stores no further event either
    assert _stored_lines(tmp_path) == stored
    assert 2000 <= _own_bytes(tmp_path) < 2000 + line_bytes
    assert len(_cap_warnings(tmp_path)) == 1
    # The results and statistics are not events: they are still written
    assert (tmp_path / "storage_statistics.json").exists()
    assert list(tmp_path.glob("test_results_*.json"))


@pytest.mark.parametrize("max_storage_size", [0, None])
def test_zero_or_none_means_unlimited(tmp_path, max_storage_size):
    case, observer = _storage_observer(tmp_path, max_storage_size)

    _send_service_errors(observer)
    stored = _stored_lines(tmp_path)
    case.teardown_observers()

    assert len(stored) == EVENTS
    assert not _cap_warnings(tmp_path)


def test_other_files_in_the_test_directory_do_not_count(tmp_path):
    (tmp_path / "server.log").write_bytes(b"x" * 50_000)
    case, observer = _storage_observer(tmp_path, 40_000)

    _send_service_errors(observer)
    stored = _stored_lines(tmp_path)
    case.teardown_observers()

    assert len(stored) == EVENTS
    assert not _cap_warnings(tmp_path)
