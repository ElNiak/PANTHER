"""The storage observer writes its test results in observers.storage.storage_format.

``StorageObserver.flush_all`` hands the configured format to
``ResultsManager.export_results``, so one ``test_results_<timestamp>.<format>``
file lands in the storage path: JSON by default, CSV when the config says so.
The format reaches the observer from the config through ``create_storage``.
The package conftest resets the StorageObserver registry and the observer
factory after each test.
"""

import csv
import json

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.experiment.events import ExperimentCompletedEvent
from panther.core.events.test import events as test_events
from panther.core.observer.factory import create_storage, get_observer_factory
from panther.core.observer.impl.storage_observer import StorageObserver


def _record_one_passed_test(observer):
    observer.on_test_completed(
        test_events.TestCompletedEvent(test_id="tid-1", test_name="quic_handshake")
    )


def _results_files(storage_path):
    return sorted(p.name for p in storage_path.glob("test_results_*"))


def test_flush_writes_one_json_results_file_by_default(tmp_path):
    observer = StorageObserver(storage_path=str(tmp_path / "storage"))
    _record_one_passed_test(observer)

    observer.flush_all()

    files = _results_files(observer.storage_path)
    assert len(files) == 1
    assert files[0].endswith(".json")
    exported = json.loads((observer.storage_path / files[0]).read_text())
    assert [r["test_name"] for r in exported["results"]] == ["quic_handshake"]
    assert exported["summary"]["total_tests"] == 1


def test_flush_writes_one_csv_results_file_when_the_format_is_csv(tmp_path):
    observer = StorageObserver(
        storage_path=str(tmp_path / "storage"), storage_format="csv"
    )
    _record_one_passed_test(observer)

    observer.flush_all()

    files = _results_files(observer.storage_path)
    assert len(files) == 1
    assert files[0].endswith(".csv")
    with open(observer.storage_path / files[0], newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [row["test_name"] for row in rows] == ["quic_handshake"]


def test_experiment_completed_writes_the_results_file(tmp_path):
    observer = StorageObserver(storage_path=str(tmp_path / "storage"))
    _record_one_passed_test(observer)

    assert observer.on_experiment_completed(ExperimentCompletedEvent("exp-1"))

    assert [f.rsplit(".", 1)[1] for f in _results_files(observer.storage_path)] == [
        "json"
    ]


def test_create_storage_without_a_format_writes_json(tmp_path):
    get_observer_factory(GlobalConfig())
    observer = create_storage(output_dir=str(tmp_path / "storage"))
    _record_one_passed_test(observer)

    observer.flush_all()

    assert observer.storage_format == "json"
    files = _results_files(observer.storage_path)
    assert len(files) == 1
    assert files[0].endswith(".json")


def test_create_storage_takes_the_format_from_the_observer_config(tmp_path):
    config = GlobalConfig()
    config.observers.storage.storage_format = "csv"
    get_observer_factory(config)

    observer = create_storage(output_dir=str(tmp_path / "storage"))
    _record_one_passed_test(observer)
    observer.flush_all()

    assert observer.storage_format == "csv"
    assert [f.rsplit(".", 1)[1] for f in _results_files(observer.storage_path)] == [
        "csv"
    ]


def test_an_unknown_storage_format_is_refused(tmp_path):
    with pytest.raises(ValueError, match="sqlite"):
        StorageObserver(storage_path=str(tmp_path / "storage"), storage_format="sqlite")
