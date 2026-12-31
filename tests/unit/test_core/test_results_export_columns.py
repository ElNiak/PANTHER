"""The columns of the CSV and Markdown exports of the test results.

In the CSV export ``test_name``, ``result`` and ``timestamp`` hold the
result's own values, the ones the JSON export writes at a result's top level.
A result's data can hold keys of the same names: an outside plugin's event
does, and its raw values go to ``data.<key>`` columns, which only such data
adds. The results of PANTHER's own completed and failed tests add none. The
Markdown export's table has one header cell per column. The package conftest
resets the StorageObserver registry after each test, and its no_handler_left
closes the log files the observers opened.
"""

import csv
import json
from datetime import datetime

import pytest

from panther.core.events.base.event_base import BaseEvent, EventType
from panther.core.events.test import events as test_events
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.observer.management.results_manager import ResultsManager

pytestmark = pytest.mark.usefixtures("no_handler_left")

OWN_COLUMNS = ("test_name", "result", "timestamp")
NOON = "2026-01-02T12:00:00"


def _result(**fields):
    return {"test_name": "test-a", "result": True, "timestamp": NOON, **fields}


def _rows(path):
    with open(path, newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def _csv_rows(tmp_path, *results):
    """Return the rows of a CSV export of these results."""
    manager = ResultsManager(output_dir=str(tmp_path))
    for result in results:
        manager.aggregator.add_result(result)
    return _rows(manager.export_results("csv", "results.csv"))


def _flushed_csv_rows(tmp_path, *events):
    """Return the observer's records of these events and the CSV rows it flushes."""
    observer = StorageObserver(storage_path=str(tmp_path), storage_format="csv")
    for event in events:
        observer.on_event(event)
    recorded = observer.results_manager.get_all_results()
    observer.flush_all()
    (exported,) = tmp_path.glob("test_results_*.csv")
    return recorded, _rows(exported)


@pytest.mark.parametrize(
    "sent",
    [1766743200.5, "2026-01-02T12:00:00Z", "2026/01/02 12:00:00"],
    ids=["number", "z-suffix", "slashes"],
)
def test_a_plugins_event_keeps_its_raw_time_beside_the_recorded_one(tmp_path, sent):
    data = {"test_name": "test-a", "result": "ok", "timestamp": sent, "loss": 3}
    event = BaseEvent("plugin_result", EventType.TEST, "test-a", data)

    (record,), (row,) = _flushed_csv_rows(tmp_path, event)

    datetime.fromisoformat(row["timestamp"])
    assert row == {
        "test_name": "test-a",
        "result": "ok",
        "timestamp": record["timestamp"],
        "data.test_name": "test-a",
        "data.result": "ok",
        "data.timestamp": str(sent),
        "loss": "3",
    }


def test_the_csv_and_json_exports_show_the_same_own_values(tmp_path):
    manager = ResultsManager(output_dir=str(tmp_path))
    raw = {"test_name": "raw-name", "result": "raw-result", "timestamp": "raw-time"}
    manager.aggregator.add_result(_result(data=raw))

    (row,) = _rows(manager.export_results("csv", "results.csv"))
    with open(manager.export_results("json", "results.json"), encoding="utf-8") as file:
        (exported,) = json.load(file)["results"]

    own = {key: str(exported[key]) for key in OWN_COLUMNS}
    assert own == {"test_name": "test-a", "result": "True", "timestamp": NOON}
    assert {key: row[key] for key in OWN_COLUMNS} == own
    assert {key: row[f"data.{key}"] for key in OWN_COLUMNS} == raw


@pytest.mark.parametrize("key", OWN_COLUMNS)
def test_only_the_keys_the_data_holds_get_a_column(tmp_path, key):
    rows = _csv_rows(tmp_path, _result(data={key: "raw"}), _result(data={key: None}))
    rows += _csv_rows(tmp_path, _result(data={key: "raw"}), _result(data={}))

    assert {frozenset(row) for row in rows} == {
        frozenset({*OWN_COLUMNS, f"data.{key}"})
    }
    assert [row[f"data.{key}"] for row in rows] == ["raw", "", "raw", ""]
    own = {"test_name": "test-a", "result": "True", "timestamp": NOON}
    assert all({name: row[name] for name in OWN_COLUMNS} == own for row in rows)


def test_a_data_key_named_like_a_raw_column_keeps_its_own_column(tmp_path):
    (first, second) = _csv_rows(
        tmp_path,
        _result(data={"timestamp": "raw"}),
        _result(data={"data.timestamp": "other"}),
    )

    assert first["data.data.timestamp"] == "raw"
    assert first["data.timestamp"] == ""
    assert second["data.data.timestamp"] == ""
    assert second["data.timestamp"] == "other"


def test_a_raw_column_moves_on_until_no_data_key_has_its_name(tmp_path):
    data = {"timestamp": "raw", "data.timestamp": "p", "data.data.timestamp": "q"}

    (row,) = _csv_rows(tmp_path, _result(data=data))

    assert row == {
        "test_name": "test-a",
        "result": "True",
        "timestamp": NOON,
        "data.timestamp": "p",
        "data.data.timestamp": "q",
        "data.data.data.timestamp": "raw",
    }


def test_the_results_of_panthers_own_tests_add_no_raw_column(tmp_path):
    _, rows = _flushed_csv_rows(
        tmp_path,
        test_events.TestCompletedEvent(test_id="id-1", test_name="test-a"),
        test_events.TestFailedEvent(test_id="id-2", test_name="test-b"),
    )

    assert [(row["test_name"], row["result"]) for row in rows] == [
        ("test-a", "True"),
        ("test-b", "False"),
    ]
    assert set(rows[0]) == {*OWN_COLUMNS, "test_id", "duration", "failure_reason"}


def test_the_markdown_table_has_one_header_cell_per_column(tmp_path):
    manager = ResultsManager(output_dir=str(tmp_path))
    manager.aggregator.add_result(_result())

    path = manager.export_results("md", "results.md")

    with open(path, encoding="utf-8") as file:
        table = [line for line in file.read().splitlines() if line.startswith("|")]
    header, separator, row = (
        [cell.strip() for cell in line.strip("|").split("|")] for line in table
    )
    assert header == ["Test Name", "Result", "Timestamp"]
    assert len(header) == len(separator) == len(row)
