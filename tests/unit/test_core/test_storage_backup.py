"""A test's storage observer backs up the files it wrote at test teardown.

After ``flush_all``, ``teardown_observers`` calls ``backup_data`` when
observers.storage.auto_backup is on (the default). The backup holds only the
observer's own files (its .jsonl files, its results export and its statistics
file): a ``backup_<timestamp>/`` directory in the test's directory, or a
``backup_<timestamp>.tar.gz`` archive there when enable_compression is on. A
backup is made at most once per backup_interval seconds. The events are sent
through a real ``TestEventEmitter``, as a test case sends them; the package
conftest resets the EventManager, the StorageObserver registry and the
observer factory after each test.
"""

import logging
import tarfile
import time

from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.test import emitter as test_emitter
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin

TEST_NAME = "quic_handshake"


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
        self.logger = logging.Logger(f"tests.storage_backup.{test_name}")


def _config(**storage):
    config = GlobalConfig()
    config.observers.logger.enabled = False
    config.observers.metrics.enabled = False
    for key, value in storage.items():
        setattr(config.observers.storage, key, value)
    return config


def _run(case):
    """Run one test's observer lifecycle, as a test case and run_tests do."""
    case.setup_observers()
    emitter = test_emitter.TestEventEmitter(case.event_manager, case.test_name)
    emitter.emit_execution_started(steps=["pre_commands", "wait", "post_commands"])
    emitter.emit_completed(total_duration_seconds=1.5)
    case.teardown_observers()
    case.event_manager.cleanup_scoped_observers("test")


def _own_files(test_dir):
    """Name the files the storage observer writes in a test's directory."""
    names = {path.name for path in test_dir.glob("*.jsonl")}
    names |= {path.name for path in test_dir.glob("test_results_*.json")}
    names.add("storage_statistics.json")
    return names


def _backup_lines(test_dir):
    log_text = (test_dir / "storage_observer.log").read_text()
    return [line for line in log_text.splitlines() if "Data backup created" in line]


def test_each_test_gets_one_backup_of_its_own_files_by_default(tmp_path):
    (tmp_path / "server.log").write_text("a service's own log\n")
    case = _TestCaseObservers(
        _config(), EventManager.get_instance(), TEST_NAME, tmp_path
    )

    _run(case)

    backups = sorted(tmp_path.glob("backup_*"))
    assert [path.is_dir() for path in backups] == [True]
    backed_up = {path.name for path in backups[0].iterdir()}
    assert backed_up == _own_files(tmp_path)
    assert {"events.jsonl", "storage_statistics.json"} <= backed_up
    assert "server.log" not in backed_up
    assert "storage_observer.log" not in backed_up


def test_compression_writes_one_tar_gz_archive(tmp_path):
    config = _config(enable_compression=True)
    case = _TestCaseObservers(config, EventManager.get_instance(), TEST_NAME, tmp_path)

    _run(case)

    backups = sorted(tmp_path.glob("backup_*"))
    assert len(backups) == 1
    assert backups[0].name.endswith(".tar.gz")
    folder = backups[0].name[: -len(".tar.gz")]
    with tarfile.open(backups[0], "r:gz") as archive:
        members = archive.getnames()
    assert {name.split("/", 1)[0] for name in members} == {folder}
    assert {name.split("/", 1)[1] for name in members} == _own_files(tmp_path)


def test_auto_backup_off_writes_no_backup(tmp_path):
    config = _config(auto_backup=False)
    case = _TestCaseObservers(config, EventManager.get_instance(), TEST_NAME, tmp_path)

    _run(case)

    assert list(tmp_path.glob("backup_*")) == []
    assert (tmp_path / "storage_statistics.json").exists()


def test_a_rerun_within_backup_interval_is_not_backed_up_again(tmp_path, monkeypatch):
    case = _TestCaseObservers(
        _config(), EventManager.get_instance(), TEST_NAME, tmp_path
    )

    _run(case)
    _run(case)
    assert len(_backup_lines(tmp_path)) == 1

    later = time.time() + 3601
    monkeypatch.setattr(time, "time", lambda: later)
    _run(case)
    assert len(_backup_lines(tmp_path)) == 2


def test_the_config_values_reach_the_observer(tmp_path):
    config = _config(
        enable_compression=True,
        auto_backup=False,
        backup_interval=120,
        max_storage_size=5000,
    )
    case = _TestCaseObservers(config, EventManager.get_instance(), TEST_NAME, tmp_path)
    case.setup_observers()

    registered = case.event_manager.get_registered_observer(f"test_storage_{TEST_NAME}")
    observer = registered[0]
    assert observer.enable_compression is True
    assert observer.auto_backup is False
    assert observer.backup_interval == 120
    assert observer.max_storage_size == 5000


def test_the_default_config_turns_compression_off(tmp_path):
    case = _TestCaseObservers(
        _config(), EventManager.get_instance(), TEST_NAME, tmp_path
    )
    case.setup_observers()

    registered = case.event_manager.get_registered_observer(f"test_storage_{TEST_NAME}")
    assert registered[0].enable_compression is False
    assert registered[0].auto_backup is True
