"""The storage observer writes its held events early, by time and by count.

observers.storage.flush_interval is the most seconds the pending events wait:
the first event handled once that many seconds have passed since the last
write to events.jsonl writes them all there, without running flush_all.
observers.storage.buffer_size is the most stored events the observer holds:
once it holds that many, it writes them to events.jsonl and to their category
files and frees them, and the statistics still count them. The constructor
reads both settings as the config reads them, and refuses what the config
refuses, at a new path and at one already in use. The observer handles one
event at a time, so events sent from two threads are each written once, a
flush_all, statistics read, backup, events query or data export from another
thread waits for a write in progress, and an event waits for a statistics read
or a data export in progress. A CSV data export names each typed event's id
and type, a JSON one embeds the statistics its own flush_all wrote, and one in
an unknown format writes and clears no event or result. The statistics'
events_stored counts each event written to events.jsonl, of a known type or
not, and none that the storage cap or a failed write kept out of it. A JSON,
HTML or Markdown export of the recorded results reads the results and their
summary at one moment. The statistics read the results' summary, each test's
results and the results' counts by category (not category_counts, which counts
events) at one moment. So a result recorded meanwhile is in all of what one
such read covers or in none of it. A flush_all exports, counts and clears the
results at one moment too, so a result recorded meanwhile is exported by the
next one. A flush_all whose statistics file cannot be written raises, leaves
the file of an earlier flush whole and forgets the results it exported; the
next statistics written count what it could not. Of exports named by the clock
and made one after another, none writes over an earlier one. A result whose
test name or category JSON cannot write as a key, or that cannot be hashed, is
recorded under its text. In the test name and timestamp cells the HTML export
escapes &, < and >, and the Markdown export writes & and < as entities, escapes
a backslash and | with a backslash, and writes a line break as <br>. The
results' CSV export leaves out data that is not a mapping. The observer is built with
create_storage from a global config, as a test case builds it; the package
conftest resets the StorageObserver registry and the observer factory after
each test.
"""

import csv
import errno
import json
import logging
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.base.event_base import BaseEvent, EventType
from panther.core.events.experiment.events import ExperimentExecutionStartedEvent
from panther.core.events.metrics.events import MetricCollectedEvent
from panther.core.events.service.events import ServiceErrorEvent
from panther.core.events.test.events import TestExecutionStartedEvent
from panther.core.observer.factory import create_storage
from panther.core.observer.impl import storage_observer
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.observer.management import results_manager as results_module


def _storage_observer(tmp_path, **storage_settings):
    config = GlobalConfig()
    config.observers.storage.auto_backup = False
    for key, value in storage_settings.items():
        setattr(config.observers.storage, key, value)
    return create_storage(global_config=config, output_dir=str(tmp_path))


def _lines(path):
    return path.read_text().splitlines() if path.exists() else []


def _test_started(index):
    return TestExecutionStartedEvent(test_id=f"test-{index}", steps=["run"])


def _experiment_started(index, test_count=1):
    return ExperimentExecutionStartedEvent(
        experiment_id=f"experiment-{index}", test_count=test_count
    )


def _service_error(index):
    return ServiceErrorEvent(
        service_id=f"service-{index}", service_name="server", error_message="down"
    )


@pytest.fixture
def clock(monkeypatch):
    """Freeze time.time at a whole second for the whole process; the test moves it.

    The observer reads the clock through the time module, which every thread
    and module shares, so the frozen clock is theirs too while the test runs.
    """
    now = [1_000_000.0]
    monkeypatch.setattr(storage_observer.time, "time", lambda: now[0])
    return now


class _PausingValue:
    """Event data whose text form, once armed, pauses the first write of it.

    The observer writes an event's data with ``json.dumps(..., default=str)``,
    so the write that first asks for this value's text waits until the test
    releases it. An event's id is computed from its data when the event is
    built, so the value is armed only after the events are built.
    """

    def __init__(self):
        self.armed = False
        self.paused = threading.Event()
        self.released = threading.Event()
        self.arming = threading.Lock()

    def __str__(self):
        with self.arming:
            pause, self.armed = self.armed, False
        if pause:
            self.paused.set()
            self.released.wait(timeout=30)
        return "1"


class _PausingCategories(list):
    """Category names to export, whose iteration waits until the test releases it.

    An export iterates the categories it is given once its flush_all has
    returned, before it opens any category file, so the export pauses there.
    """

    def __init__(self, names):
        super().__init__(names)
        self.paused = threading.Event()
        self.released = threading.Event()

    def __iter__(self):
        self.paused.set()
        self.released.wait(timeout=30)
        return super().__iter__()


class _RecordingLock:
    """A re-entrant lock that notes each take by a thread not yet holding it.

    Reads made in one hold take the lock once this way, however often they
    take it again inside; reads split over two holds take it twice.
    """

    def __init__(self, lock):
        self.lock = lock
        self.takers = []
        self.held = threading.local()

    def acquire(self, *args, **kwargs):
        taken = self.lock.acquire(*args, **kwargs)
        if taken:
            depth = getattr(self.held, "depth", 0)
            if depth == 0:
                self.takers.append(threading.get_ident())
            self.held.depth = depth + 1
        return taken

    def release(self):
        self.held.depth -= 1
        self.lock.release()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc_info):
        self.release()

    def takes_by_this_thread(self):
        return self.takers.count(threading.get_ident())


def _record_the_locks_takes(monkeypatch, aggregator):
    """Put a recording lock around the aggregator's own lock and return it."""
    lock = _RecordingLock(aggregator.lock)
    monkeypatch.setattr(aggregator, "lock", lock)
    return lock


class _UnhashableText(str):
    """A text that defines equality alone, so hash() refuses it."""

    def __eq__(self, other):
        return str.__eq__(self, other)


class _UnhashableNumber(int):
    """A number that defines equality alone, so hash() refuses it."""

    def __eq__(self, other):
        return int.__eq__(self, other)


class _UnhashableTextOfItself(_UnhashableText):
    """An unhashable text whose str() is the same unhashable object."""

    def __str__(self):
        return self


class _NoRepr:
    """A value that cannot be shown."""

    def __repr__(self):
        raise RuntimeError("no repr")


class _OneSecond(datetime):
    """A datetime class whose clock stands still within one second."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 1, 1, 1, 1, tzinfo=tz)


def _unknown_event(index):
    return BaseEvent("note", EventType.SYSTEM, f"note-{index}")


def _one_event_for_each_store_path():
    """Return a test, system, error, metric and unknown-type event."""
    return [
        _test_started(0),
        _experiment_started(0),
        _service_error(0),
        MetricCollectedEvent(metric_name="metric-0", metric_type="counter", value=1),
        _unknown_event(0),
    ]


def _exported_events(path, export_format):
    """Return each event a data export holds, as (category, id)."""
    if export_format == "json":
        exported = json.loads(path.read_text())["events"]
        return [
            (category, event["event_id"])
            for category, events in exported.items()
            for event in events
        ]
    if export_format == "csv":
        with path.open(newline="") as file:
            return [(row["category"], row["event_id"]) for row in csv.DictReader(file)]
    return [
        (category.get("name"), event.findtext("event_id"))
        for category in ET.parse(path).getroot().iter("category")
        for event in category.iter("event")
    ]


def _send(observer, events):
    for event in events:
        observer.on_event(event)


def _passed(test_name):
    return {"test_name": test_name, "result": True}


def _try_to_add_a_result_during_a_read(monkeypatch, aggregator, method, record):
    """Have another thread try to record a result each time an aggregator read runs.

    The patched read takes its value, then has a thread take the aggregator's
    lock if it is free and add ``record``, and returns once the thread is done.
    A reader that holds the lock across its reads refuses the thread each
    time; a read made outside that hold lets the record in at once.

    Returns:
        list: For each read so far, whether the thread found the lock held.
    """
    read = getattr(aggregator, method)
    found_held = []

    def add_if_the_lock_is_free():
        if aggregator.lock.acquire(blocking=False):
            try:
                aggregator.add_result(record)
            finally:
                aggregator.lock.release()
            found_held.append(False)
        else:
            found_held.append(True)

    def read_then_try_to_add(*args, **kwargs):
        value = read(*args, **kwargs)
        adder = threading.Thread(target=add_if_the_lock_is_free)
        adder.start()
        adder.join(timeout=30)
        assert not adder.is_alive()
        return value

    monkeypatch.setattr(aggregator, method, read_then_try_to_add)
    return found_held


def _warnings_of(monkeypatch, logger_name):
    """Collect what the named logger logs at WARNING from now on."""
    warnings = []
    monkeypatch.setattr(
        logging.getLogger(logger_name),
        "warning",
        lambda message, *args: warnings.append(message % args),
    )
    return warnings


def _aggregator_warnings(monkeypatch):
    """Collect what the results aggregator logs at WARNING from now on."""
    return _warnings_of(monkeypatch, "ResultAggregator")


def _exported_names(path):
    """Return the test names each JSON results export in a folder holds."""
    return {
        file.name: [
            result["test_name"] for result in json.loads(file.read_text())["results"]
        ]
        for file in path.glob("test_results_*.json")
    }


def _statistics(path):
    return json.loads((path / "storage_statistics.json").read_text())


def _exported_total_and_rows(path, format_type):
    text = path.read_text(encoding="utf-8")
    if format_type == "json":
        exported = json.loads(text)
        return exported["summary"]["total_tests"], len(exported["results"])
    total = int(re.search(r"Total Tests: (\d+)", text).group(1))
    row_mark = ">Pass<" if format_type == "html" else "✅ Pass"
    return total, text.count(row_mark)


def test_an_event_after_the_interval_writes_the_pending_events(tmp_path, monkeypatch):
    observer = _storage_observer(tmp_path, flush_interval=1, batch_size=1000)

    observer.on_event(_test_started(1))
    assert _lines(tmp_path / "events.jsonl") == []

    later = time.time() + 2
    monkeypatch.setattr(time, "time", lambda: later)
    observer.on_event(_test_started(2))

    assert len(_lines(tmp_path / "events.jsonl")) == 2
    assert observer.pending_events == []
    # The timed write is not a flush_all: no results or statistics are written
    assert list(tmp_path.glob("test_results_*")) == []
    assert not (tmp_path / "storage_statistics.json").exists()


def test_an_event_within_the_interval_writes_nothing(tmp_path):
    observer = _storage_observer(tmp_path, flush_interval=3600, batch_size=1000)

    observer.on_event(_test_started(1))
    observer.on_event(_test_started(2))

    assert _lines(tmp_path / "events.jsonl") == []
    assert len(observer.pending_events) == 2


def test_the_held_event_cap_writes_and_frees_the_events(tmp_path):
    observer = _storage_observer(tmp_path, buffer_size=3, flush_interval=3600)

    for index in range(3):
        observer.on_event(_experiment_started(index))

    assert len(_lines(tmp_path / "system_events.jsonl")) == 3
    assert len(_lines(tmp_path / "events.jsonl")) == 3
    assert observer.pending_events == []
    assert observer.event_categories["system_events"] == []
    assert observer.get_storage_statistics()["category_counts"]["system_events"] == 3


def test_below_the_cap_the_events_stay_held(tmp_path):
    observer = _storage_observer(tmp_path, buffer_size=3, flush_interval=3600)

    for index in range(2):
        observer.on_event(_experiment_started(index))

    assert _lines(tmp_path / "system_events.jsonl") == []
    assert len(observer.event_categories["system_events"]) == 2
    assert observer.get_storage_statistics()["category_counts"]["system_events"] == 2


def test_the_statistics_count_the_events_the_cap_wrote_once(tmp_path):
    observer = _storage_observer(tmp_path, buffer_size=3, flush_interval=3600)
    for index in range(4):
        observer.on_event(_experiment_started(index))

    observer.flush_all()
    statistics_file = tmp_path / "storage_statistics.json"
    first = json.loads(statistics_file.read_text())
    observer.flush_all()
    second = json.loads(statistics_file.read_text())

    assert first["category_counts"]["system_events"] == 4
    assert len(_lines(tmp_path / "system_events.jsonl")) == 4
    assert len(_lines(tmp_path / "events.jsonl")) == 4
    assert second["category_counts"]["system_events"] == 0


def test_create_storage_passes_both_settings_to_the_observer(tmp_path):
    observer = _storage_observer(tmp_path, buffer_size=7, flush_interval=9)

    assert observer.buffer_size == 7
    assert observer.flush_interval == 9


def test_an_event_within_the_interval_after_a_timed_write_waits(tmp_path, clock):
    observer = _storage_observer(tmp_path, flush_interval=10, batch_size=1000)
    observer.on_event(_test_started(1))
    clock[0] += 10
    observer.on_event(_test_started(2))
    assert len(_lines(tmp_path / "events.jsonl")) == 2

    # The timed write starts the next interval
    clock[0] += 5
    observer.on_event(_test_started(3))

    assert len(_lines(tmp_path / "events.jsonl")) == 2
    assert len(observer.pending_events) == 1


def test_an_event_exactly_one_interval_after_the_last_write_writes(tmp_path, clock):
    observer = _storage_observer(tmp_path, flush_interval=10, batch_size=1000)
    observer.on_event(_test_started(1))

    clock[0] += 10
    observer.on_event(_test_started(2))

    assert len(_lines(tmp_path / "events.jsonl")) == 2
    assert observer.pending_events == []


def test_the_held_event_cap_writes_and_frees_test_events(tmp_path):
    observer = _storage_observer(tmp_path, buffer_size=2, flush_interval=3600)

    for index in range(2):
        observer.on_event(_test_started(index))

    assert len(_lines(tmp_path / "test_results.jsonl")) == 2
    assert len(_lines(tmp_path / "events.jsonl")) == 2
    assert observer.event_categories["test_results"] == []
    assert observer.get_storage_statistics()["category_counts"]["test_results"] == 2


def test_the_held_event_cap_writes_and_frees_error_events(tmp_path):
    observer = _storage_observer(tmp_path, buffer_size=2, flush_interval=3600)

    for index in range(2):
        observer.on_event(_service_error(index))

    # Each error event reached error_events.jsonl when it was stored
    assert len(_lines(tmp_path / "error_events.jsonl")) == 2
    assert len(_lines(tmp_path / "events.jsonl")) == 2
    assert observer.event_categories["error_events"] == []
    assert observer.get_storage_statistics()["category_counts"]["error_events"] == 2


def test_events_sent_from_two_threads_are_each_written_once(tmp_path):
    observer = _storage_observer(tmp_path, buffer_size=2, flush_interval=3600)
    value = _PausingValue()
    events = [_experiment_started(index, test_count=value) for index in range(4)]
    value.armed = True
    first = threading.Thread(target=_send, args=(observer, events[:2]))
    second = threading.Thread(target=_send, args=(observer, events[2:]))

    first.start()
    try:
        # The first thread's second event reaches the cap, whose write of
        # events.jsonl now waits
        assert value.paused.wait(timeout=30)
        second.start()
        # Handled one at a time, the second thread's events wait for the
        # first thread's write; otherwise they are stored and written now
        second.join(timeout=1)
    finally:
        value.released.set()
        first.join(timeout=30)
        if second.ident is not None:
            second.join(timeout=30)
    assert not first.is_alive()
    assert not second.is_alive()
    observer.flush_all()

    written = [
        json.loads(line)["event_id"] for line in _lines(tmp_path / "events.jsonl")
    ]
    assert len(written) == 4
    assert len(set(written)) == 4
    statistics = json.loads((tmp_path / "storage_statistics.json").read_text())
    assert statistics["category_counts"]["system_events"] == 4


@pytest.mark.parametrize(
    "method",
    [
        "flush_all",
        "get_storage_statistics",
        "backup_data",
        "query_events",
        "export_data",
    ],
)
def test_a_call_from_another_thread_waits_for_a_write_in_progress(tmp_path, method):
    observer = _storage_observer(tmp_path, buffer_size=2, flush_interval=3600)
    value = _PausingValue()
    events = [_experiment_started(index, test_count=value) for index in range(2)]
    value.armed = True
    sender = threading.Thread(target=_send, args=(observer, events))
    args = (str(tmp_path / "export.json"),) if method == "export_data" else ()
    caller = threading.Thread(target=getattr(observer, method), args=args)

    sender.start()
    try:
        # The second event reaches the cap, whose write of events.jsonl now waits
        assert value.paused.wait(timeout=30)
        caller.start()
        caller.join(timeout=1)
        # Handled one at a time, the call waits for the write to end. flush_all
        # reads the statistics, which take the lock too, so it waits even
        # without its own lock: the written-once check below pins that row.
        # export_data runs flush_all first, so it waits through it likewise;
        # test_an_event_waits_for_a_data_export_in_progress pins its own hold
        waited = caller.is_alive()
    finally:
        value.released.set()
        sender.join(timeout=30)
        if caller.ident is not None:
            caller.join(timeout=30)
    assert not sender.is_alive()
    assert not caller.is_alive()

    assert waited
    written = [
        json.loads(line)["event_id"] for line in _lines(tmp_path / "events.jsonl")
    ]
    assert len(written) == 2
    assert len(set(written)) == 2


@pytest.mark.parametrize(
    ("owner", "method"),
    [
        # Called before the read takes the counters, the held events and the
        # category counts
        pytest.param("results_manager", "get_category_stats", id="before-counters"),
        # Called for the re-read of events.jsonl
        pytest.param("observer", "query_events", id="re-read"),
    ],
)
def test_an_event_waits_for_a_statistics_read_in_progress(
    tmp_path, monkeypatch, owner, method
):
    observer = _storage_observer(tmp_path, buffer_size=2, flush_interval=3600)
    target = observer if owner == "observer" else observer.results_manager
    paused = threading.Event()
    released = threading.Event()
    call = getattr(target, method)

    def pausing_call(*args, **kwargs):
        paused.set()
        released.wait(timeout=30)
        return call(*args, **kwargs)

    monkeypatch.setattr(target, method, pausing_call)
    reader = threading.Thread(target=observer.get_storage_statistics)
    sender = threading.Thread(target=_send, args=(observer, [_experiment_started(0)]))

    reader.start()
    try:
        # The statistics read is now paused at that call, before the call
        # runs (no event has been written, so the re-read finds no file)
        assert paused.wait(timeout=30)
        sender.start()
        sender.join(timeout=1)
        # The read holds the lock at that point, so the event waits
        waited = sender.is_alive()
    finally:
        released.set()
        reader.join(timeout=30)
        if sender.ident is not None:
            sender.join(timeout=30)
    assert not reader.is_alive()
    assert not sender.is_alive()

    assert waited


@pytest.mark.parametrize("export_format", ["json", "csv", "xml"])
def test_an_event_waits_for_a_data_export_in_progress(tmp_path, export_format):
    observer = _storage_observer(tmp_path, buffer_size=2, flush_interval=3600)
    categories = _PausingCategories(["system_events"])
    export_path = tmp_path / f"export.{export_format}"
    stored, sent_meanwhile = _experiment_started(0), _experiment_started(1)
    observer.on_event(stored)
    outcomes = []

    def export():
        outcomes.append(
            observer.export_data(str(export_path), export_format, categories)
        )

    exporter = threading.Thread(target=export)
    sender = threading.Thread(target=_send, args=(observer, [sent_meanwhile]))

    exporter.start()
    try:
        # The export has run its flush_all and is now paused where it starts
        # on the category files, before it reads any of them
        assert categories.paused.wait(timeout=30)
        sender.start()
        sender.join(timeout=1)
        # The export holds the lock from its flush_all to the write of its
        # file, so the event waits
        waited = sender.is_alive()
    finally:
        categories.released.set()
        exporter.join(timeout=30)
        if sender.ident is not None:
            sender.join(timeout=30)
    assert not exporter.is_alive()
    assert not sender.is_alive()

    assert waited
    assert outcomes == [True]
    assert _exported_events(export_path, export_format) == [
        ("system_events", stored.id)
    ]


def test_a_csv_data_export_names_each_events_id_and_type(tmp_path):
    observer = _storage_observer(tmp_path)
    events = _one_event_for_each_store_path()
    _send(observer, events)
    export_path = tmp_path / "export.csv"

    assert observer.export_data(str(export_path), "csv")

    with export_path.open(newline="") as file:
        rows = [
            (row["category"], row["event_id"], row["event_type"])
            for row in csv.DictReader(file)
        ]
    test, system, error, metric, unknown = (event.id for event in events)
    assert rows == [
        ("test_results", test, "test.started"),
        ("system_events", system, "experiment.started"),
        ("system_events", unknown, "system.note"),
        ("performance_metrics", metric, "metric.collected"),
        ("error_events", error, "service.error"),
    ]


def test_a_json_data_export_embeds_the_statistics_its_flush_wrote(tmp_path):
    observer = _storage_observer(tmp_path)
    _send(observer, [_experiment_started(index) for index in range(3)])
    observer.results_manager.aggregator.add_result(_passed("test-a"))
    # Still held, so a read made before the flush would not count them by type
    assert len(observer.pending_events) == 3
    export_path = tmp_path / "export.json"

    assert observer.export_data(str(export_path))

    exported = json.loads(export_path.read_text())
    statistics = exported["metadata"]["statistics"]
    assert len(exported["events"]["system_events"]) == 3
    assert statistics["category_counts"]["system_events"] == 3
    assert statistics["events_by_type"] == {"experiment.started": 3}
    assert statistics["pending_events"] == 0
    assert statistics["results_manager_stats"] == {
        "by_test": {"test-a": 1},
        "by_category": {"default": {"success": 1, "failure": 0}},
    }
    assert statistics == _statistics(tmp_path)


@pytest.mark.parametrize("export_format", ["yaml", "", None])
def test_a_data_export_in_an_unknown_format_writes_and_clears_nothing(
    tmp_path, export_format
):
    observer = _storage_observer(tmp_path)
    observer.on_event(_experiment_started(0))
    aggregator = observer.results_manager.aggregator
    aggregator.add_result(_passed("test-a"))
    files = sorted(tmp_path.iterdir())

    assert observer.export_data(str(tmp_path / "export"), export_format) is False

    assert sorted(tmp_path.iterdir()) == files
    assert len(observer.pending_events) == 1
    assert [result["test_name"] for result in aggregator.get_all_results()] == [
        "test-a"
    ]


def test_the_statistics_count_each_stored_event_once(tmp_path):
    observer = _storage_observer(tmp_path)

    # A flush writes the count, and does not start it again
    for stored, event in enumerate(_one_event_for_each_store_path(), start=1):
        observer.on_event(event)
        statistics = observer.get_storage_statistics()
        assert (statistics["events_stored"], statistics["pending_events"]) == (
            stored - 1,
            1,
        )
        observer.flush_all()
        assert _statistics(tmp_path)["events_stored"] == stored


@pytest.mark.parametrize(
    ("event_of", "some_are_written"),
    [
        pytest.param(_experiment_started, True, id="typed"),
        # Each is written to error_events.jsonl when it is stored, which reaches
        # the cap before events.jsonl is written
        pytest.param(_service_error, False, id="typed-error"),
        pytest.param(_unknown_event, True, id="unknown-type"),
    ],
)
def test_the_statistics_count_no_event_the_storage_cap_kept_out(
    tmp_path, event_of, some_are_written
):
    observer = _storage_observer(tmp_path, max_storage_size=1500)
    _send(observer, [event_of(index) for index in range(20)])

    observer.flush_all()

    written = len(_lines(tmp_path / "events.jsonl"))
    assert written < 20
    assert (written > 0) is some_are_written
    assert _statistics(tmp_path)["events_stored"] == written


def test_the_statistics_count_no_event_a_failed_write_lost(tmp_path):
    observer = _storage_observer(tmp_path)
    # No line can be written to a folder
    (tmp_path / "events.jsonl").mkdir()
    _send(observer, [_experiment_started(0), _unknown_event(0)])

    observer.flush_all()

    assert _statistics(tmp_path)["events_stored"] == 0


# The read of the summary, and the read of the rows
@pytest.mark.parametrize("method", ["get_summary", "get_all_results"])
@pytest.mark.parametrize("format_type", ["json", "html", "md"])
def test_an_export_counts_the_results_it_writes(
    tmp_path, monkeypatch, format_type, method
):
    observer = _storage_observer(tmp_path)
    results_manager = observer.results_manager
    results_manager.aggregator.add_result(_passed("test-a"))
    found_held = _try_to_add_a_result_during_a_read(
        monkeypatch, results_manager.aggregator, method, _passed("test-a")
    )
    lock = _record_the_locks_takes(monkeypatch, results_manager.aggregator)

    exported = results_manager.export_results(
        format_type, filename=f"results.{format_type}"
    )

    # No result can be recorded during the export's reads, nor between them
    assert found_held
    assert all(found_held)
    assert lock.takes_by_this_thread() == 1
    assert _exported_total_and_rows(tmp_path / exported, format_type) == (1, 1)


# The read of the tests' names, and the read of the category counts
@pytest.mark.parametrize("method", ["get_summary", "get_category_stats"])
def test_the_statistics_count_each_result_once_by_test_and_by_category(
    tmp_path, monkeypatch, method
):
    observer = _storage_observer(tmp_path)
    aggregator = observer.results_manager.aggregator
    aggregator.add_result(_passed("test-a"))
    found_held = _try_to_add_a_result_during_a_read(
        monkeypatch, aggregator, method, _passed("test-a")
    )
    lock = _record_the_locks_takes(monkeypatch, aggregator)

    statistics = observer.get_storage_statistics()["results_manager_stats"]

    # No result can be recorded during the statistics' reads, nor between them
    assert found_held
    assert all(found_held)
    assert lock.takes_by_this_thread() == 1
    assert statistics["by_test"] == {"test-a": 1}
    assert statistics["by_category"] == {"default": {"success": 1, "failure": 0}}


def test_the_statistics_read_the_results_managers_summary_and_each_tests_results(
    tmp_path, monkeypatch
):
    observer = _storage_observer(tmp_path)
    results_manager = observer.results_manager
    aggregator = results_manager.aggregator
    for test_name in ("test-a", "test-b"):
        aggregator.add_result(_passed(test_name))
    # Both answers differ from what is recorded (one result for each test), so
    # the statistics show them only if they are read from these two calls
    summary = {**results_manager.get_summary(), "tests": ["test-b"]}
    results_by_test = {"test-b": [_passed("test-b")] * 3}
    monkeypatch.setattr(results_manager, "get_summary", lambda: summary)
    monkeypatch.setattr(
        aggregator,
        "get_results_by_test",
        lambda test_name: results_by_test.get(test_name, []),
    )

    statistics = observer.get_storage_statistics()["results_manager_stats"]

    assert statistics["by_test"] == {"test-b": 3}


@pytest.mark.parametrize(
    ("owner", "method", "moment"),
    [
        # As soon as the export has read the results and returned
        pytest.param("results_manager", "export_results", "after", id="after-export"),
        # Called after the export
        pytest.param(
            "observer", "get_storage_statistics", "before", id="before-statistics"
        ),
        # Called after the statistics are written
        pytest.param("results_manager", "clear_results", "before", id="before-clear"),
    ],
)
def test_a_result_recorded_during_a_flush_is_exported_by_the_next_one(
    tmp_path, monkeypatch, owner, method, moment
):
    observer = _storage_observer(tmp_path)
    aggregator = observer.results_manager.aggregator
    aggregator.add_result(_passed("test-a"))
    target = observer if owner == "observer" else observer.results_manager
    step = getattr(target, method)
    tried = threading.Event()

    def add_now_or_once_the_lock_is_free():
        # An add the flush lets in lands before the flush goes on
        if aggregator.lock.acquire(blocking=False):
            try:
                aggregator.add_result(_passed("test-b"))
            finally:
                aggregator.lock.release()
            tried.set()
        else:
            tried.set()
            aggregator.add_result(_passed("test-b"))

    adder = threading.Thread(target=add_now_or_once_the_lock_is_free)

    def add_meanwhile():
        adder.start()
        assert tried.wait(timeout=30)

    def step_with_a_result_added(*args):
        if moment == "before":
            add_meanwhile()
        value = step(*args)
        if moment == "after":
            add_meanwhile()
        return value

    try:
        with monkeypatch.context() as patched:
            patched.setattr(target, method, step_with_a_result_added)
            observer.flush_all()
    finally:
        # The flush has let the lock go, so the adder ends
        if adder.ident is not None:
            adder.join(timeout=30)
    assert not adder.is_alive()
    observer.flush_all()

    # Each flush writes a file of its own, even within one second
    assert sorted(_exported_names(tmp_path).values()) == [["test-a"], ["test-b"]]


@pytest.mark.parametrize("storage_format", ["json", "csv"])
@pytest.mark.parametrize("statistics_fail", [False, True], ids=["written", "refused"])
def test_a_flush_takes_the_results_lock_once(
    tmp_path, monkeypatch, storage_format, statistics_fail
):
    observer = _storage_observer(tmp_path, storage_format=storage_format)
    aggregator = observer.results_manager.aggregator
    aggregator.add_result(_passed("test-a"))
    lock = _record_the_locks_takes(monkeypatch, aggregator)

    if statistics_fail:
        (tmp_path / "storage_statistics.json").mkdir()
        with pytest.raises(OSError):
            observer.flush_all()
    else:
        observer.flush_all()

    # A second hold, for the clear say, would let a result in between the two
    assert lock.takes_by_this_thread() == 1
    assert aggregator.get_all_results() == []


def test_a_statistics_file_that_cannot_be_written_loses_no_count(tmp_path):
    observer = _storage_observer(tmp_path)
    aggregator = observer.results_manager.aggregator
    statistics_file = tmp_path / "storage_statistics.json"
    statistics_file.mkdir()

    # Two flushes fail, then one succeeds, each with an event and two results
    for index in range(3):
        observer.on_event(_experiment_started(index))
        aggregator.add_result({**_passed("test-a"), "category": "smoke"})
        aggregator.add_result({"test_name": f"test-{index}", "result": False})
        if index < 2:
            with pytest.raises(OSError):
                observer.flush_all()
            # Nothing is left beside the file, and the results are exported
            assert list(tmp_path.glob("*storage_statistics*")) == [statistics_file]
            assert list(tmp_path.glob(".*")) == []
            assert aggregator.get_all_results() == []
        else:
            statistics_file.rmdir()
            observer.flush_all()

    written = _statistics(tmp_path)
    assert written["category_counts"]["system_events"] == 3
    assert written["results_manager_stats"] == {
        "by_test": {"test-a": 3, "test-0": 1, "test-1": 1, "test-2": 1},
        "by_category": {
            "smoke": {"success": 3, "failure": 0},
            "default": {"success": 0, "failure": 3},
        },
    }
    assert sorted(_exported_names(tmp_path).values()) == [
        ["test-a", "test-0"],
        ["test-a", "test-1"],
        ["test-a", "test-2"],
    ]

    # What a written file counted is not counted again
    observer.flush_all()
    written = _statistics(tmp_path)
    assert written["category_counts"]["system_events"] == 0
    assert written["results_manager_stats"] == {"by_test": {}, "by_category": {}}


def test_a_statistics_write_that_stops_part_way_leaves_the_earlier_file_whole(
    tmp_path, monkeypatch
):
    observer = _storage_observer(tmp_path)
    aggregator = observer.results_manager.aggregator
    aggregator.add_result(_passed("test-a"))
    observer.flush_all()
    earlier = (tmp_path / "storage_statistics.json").read_text()
    aggregator.add_result(_passed("test-b"))
    dump = json.dump

    def dump_until_the_disk_is_full(data, file, **kwargs):
        # The results export goes through json.dump too, and succeeds
        if "results_manager_stats" not in data:
            return dump(data, file, **kwargs)
        file.write('{"events_stored": ')
        file.flush()
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(json, "dump", dump_until_the_disk_is_full)
        with pytest.raises(OSError, match="No space left on device"):
            observer.flush_all()

    assert (tmp_path / "storage_statistics.json").read_text() == earlier
    assert list(tmp_path.glob("*storage_statistics*")) == [
        tmp_path / "storage_statistics.json"
    ]
    assert list(tmp_path.glob(".*")) == []
    observer.flush_all()
    assert _statistics(tmp_path)["results_manager_stats"]["by_test"] == {"test-b": 1}

    # The file written on the way is no file of the observer's to back up
    assert observer.backup_data(str(tmp_path / "backup"))
    assert {path.name for path in (tmp_path / "backup").iterdir()} == {
        "storage_statistics.json",
        *_exported_names(tmp_path),
    }


def test_two_observers_can_write_their_statistics_into_one_folder_at_once(
    tmp_path, monkeypatch
):
    first = _storage_observer(tmp_path)
    StorageObserver.clear_instances()
    second = _storage_observer(tmp_path)
    assert second is not first
    first.results_manager.aggregator.add_result(_passed("test-a"))
    second.results_manager.aggregator.add_result(_passed("test-b"))
    dump = json.dump
    second_flushes = [second.flush_all]

    def dump_once_the_second_has_flushed(data, file, **kwargs):
        # The first observer's statistics file is open, and not yet written
        if "results_manager_stats" in data and second_flushes:
            second_flushes.pop()()
        return dump(data, file, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(json, "dump", dump_once_the_second_has_flushed)
        first.flush_all()

    assert second_flushes == []
    assert second.results_manager.get_all_results() == []
    # The first observer wrote last
    assert _statistics(tmp_path)["results_manager_stats"]["by_test"] == {"test-a": 1}
    assert list(tmp_path.glob(".*")) == []


def test_the_statistics_file_has_the_mode_the_results_export_has(tmp_path):
    observer = _storage_observer(tmp_path)
    observer.results_manager.aggregator.add_result(_passed("test-a"))

    observer.flush_all()

    (exported,) = tmp_path.glob("test_results_*.json")
    statistics_file = tmp_path / "storage_statistics.json"
    assert statistics_file.stat().st_mode == exported.stat().st_mode


def test_a_flush_that_writes_neither_file_keeps_the_results_recorded(
    tmp_path, monkeypatch
):
    observer = _storage_observer(tmp_path)
    results_manager = observer.results_manager
    results_manager.aggregator.add_result(_passed("test-a"))
    (tmp_path / "storage_statistics.json").mkdir()

    with monkeypatch.context() as patched:
        patched.setattr(results_manager.exporter, "export", lambda *args: False)
        with pytest.raises(OSError):
            observer.flush_all()
    assert len(results_manager.get_all_results()) == 1
    (tmp_path / "storage_statistics.json").rmdir()
    observer.flush_all()

    assert list(_exported_names(tmp_path).values()) == [["test-a"]]
    assert _statistics(tmp_path)["results_manager_stats"]["by_test"] == {"test-a": 1}


def test_flushes_within_one_second_each_keep_their_own_results_file(
    tmp_path, monkeypatch
):
    observer = _storage_observer(tmp_path)
    monkeypatch.setattr(results_module, "datetime", _OneSecond)

    for test_names in (["test-a"], ["test-b"], []):
        for test_name in test_names:
            observer.results_manager.aggregator.add_result(_passed(test_name))
        observer.flush_all()

    # The last flush had no new result
    assert _exported_names(tmp_path) == {
        "test_results_20260101_010101.json": ["test-a"],
        "test_results_20260101_010101_2.json": ["test-b"],
        "test_results_20260101_010101_3.json": [],
    }


def test_an_export_does_not_write_through_a_dangling_link(tmp_path, monkeypatch):
    observer = _storage_observer(tmp_path)
    monkeypatch.setattr(results_module, "datetime", _OneSecond)
    observer.results_manager.aggregator.add_result(_passed("test-a"))
    link = tmp_path / "test_results_20260101_010101.json"
    link.symlink_to(tmp_path / "gone.json")

    observer.flush_all()

    assert not (tmp_path / "gone.json").exists()
    link.unlink()
    assert _exported_names(tmp_path) == {
        "test_results_20260101_010101_2.json": ["test-a"]
    }


def test_an_export_to_a_name_the_caller_gives_writes_over_the_earlier_one(tmp_path):
    results_manager = _storage_observer(tmp_path).results_manager
    for test_name in ("test-a", "test-b"):
        results_manager.clear_results()
        results_manager.aggregator.add_result(_passed(test_name))
        results_manager.export_results("json", filename="test_results_mine.json")

    assert _exported_names(tmp_path) == {"test_results_mine.json": ["test-b"]}


@pytest.mark.parametrize("data", [None, ["a", "b"], "text", 3, ("a", "b")], ids=repr)
def test_a_csv_flush_leaves_out_data_that_is_not_a_mapping(tmp_path, monkeypatch, data):
    observer = _storage_observer(tmp_path, storage_format="csv")
    aggregator = observer.results_manager.aggregator
    warnings = _warnings_of(monkeypatch, "ResultsExporter")
    aggregator.add_result({**_passed("test-a"), "data": {"duration": 5}})
    aggregator.add_result({**_passed("test-b"), "data": data})
    aggregator.add_result({**_passed("test-c"), "data": data})

    observer.flush_all()

    (exported,) = tmp_path.glob("test_results_*.csv")
    with exported.open(newline="") as file:
        rows = list(csv.DictReader(file))
    assert [(row["test_name"], row["duration"]) for row in rows] == [
        ("test-a", "5"),
        ("test-b", ""),
        ("test-c", ""),
    ]
    assert set(rows[0]) == {"test_name", "result", "timestamp", "duration"}
    assert aggregator.get_all_results() == []
    if data is None:
        assert warnings == []
    else:
        # One warning for the export, which names each value left out
        assert len(warnings) == 1
        assert f"test-b: {data!r}" in warnings[0]
        assert f"test-c: {data!r}" in warnings[0]
        assert "test-a" not in warnings[0]


@pytest.mark.parametrize(
    ("data", "shown"),
    [
        pytest.param("x" * 100_000, "test-a: 'xxx", id="long-text"),
        pytest.param(_NoRepr(), "test-a: <_NoRepr instance at ", id="no-repr"),
    ],
)
def test_a_csv_flush_names_left_out_data_in_short(tmp_path, monkeypatch, data, shown):
    observer = _storage_observer(tmp_path, storage_format="csv")
    aggregator = observer.results_manager.aggregator
    warnings = _warnings_of(monkeypatch, "ResultsExporter")
    aggregator.add_result({**_passed("test-a"), "data": data})

    observer.flush_all()

    assert aggregator.get_all_results() == []
    assert len(warnings) == 1
    assert shown in warnings[0]
    assert len(warnings[0]) < 200


def _csv_warning_beside_a_good_result(tmp_path, monkeypatch, data):
    """Flush a good result and one with this data in csv; return the one warning."""
    observer = _storage_observer(tmp_path, storage_format="csv")
    aggregator = observer.results_manager.aggregator
    warnings = _warnings_of(monkeypatch, "ResultsExporter")
    aggregator.add_result({**_passed("test-a"), "data": {"duration": 5}})
    aggregator.add_result({**_passed("test-b"), "data": data})

    observer.flush_all()

    (exported,) = tmp_path.glob("test_results_*.csv")
    with exported.open(newline="") as file:
        rows = list(csv.DictReader(file))
    assert [(row["test_name"], row["duration"]) for row in rows] == [
        ("test-a", "5"),
        ("test-b", ""),
    ]
    assert aggregator.get_all_results() == []
    (warning,) = warnings
    return warning


@pytest.mark.parametrize(
    ("name", "module"), [("set", "builtins"), ("array", "array")], ids=["set", "array"]
)
def test_a_csv_flush_keeps_its_rows_beside_data_of_a_class_named_like_a_container(
    tmp_path, monkeypatch, name, module
):
    # reprlib shows such an object as the container its class is named after
    data = type(name, (), {"__module__": module})()

    warning = _csv_warning_beside_a_good_result(tmp_path, monkeypatch, data)

    assert warning.endswith(f": test-b: <{name} whose text cannot be built>")


@pytest.fixture
def _integer_digit_limit():
    """Python's default limit on an integer's text, whatever the environment sets."""
    limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    yield
    sys.set_int_max_str_digits(limit)


@pytest.mark.skipif(
    not hasattr(sys, "set_int_max_str_digits"),
    reason="this Python has no limit on an integer's text",
)
@pytest.mark.usefixtures("_integer_digit_limit")
def test_a_csv_flush_keeps_its_rows_beside_an_integer_too_long_to_write(
    tmp_path, monkeypatch
):
    warning = _csv_warning_beside_a_good_result(tmp_path, monkeypatch, [10**5000])

    # Some Python versions shorten such an integer, so only the name is pinned
    assert "test-b: " in warning
    assert len(warning) < 200


def test_a_result_whose_test_name_cannot_be_hashed_leaves_flush_all_working(
    tmp_path,
):
    observer = _storage_observer(tmp_path)
    aggregator = observer.results_manager.aggregator
    aggregator.add_result(_passed("test-a"))
    # add_result records such a result under the text of its name
    aggregator.add_result(_passed(["test-b", "test-c"]))
    assert len(aggregator.get_all_results()) == 2

    statistics = observer.get_storage_statistics()["results_manager_stats"]
    assert statistics["by_test"] == {"test-a": 1, "['test-b', 'test-c']": 1}

    observer.flush_all()

    assert aggregator.get_all_results() == []
    assert (tmp_path / "storage_statistics.json").exists()


@pytest.mark.parametrize(
    "value", [["a", "b"], ("a", "b")], ids=["unhashable-list", "hashable-tuple"]
)
@pytest.mark.parametrize("field", ["test_name", "category"])
def test_a_name_or_category_json_cannot_key_by_is_recorded_as_its_text(
    tmp_path, monkeypatch, field, value
):
    observer = _storage_observer(tmp_path)
    aggregator = observer.results_manager.aggregator
    good = {"test_name": "test-a", "category": "smoke", "result": True}
    aggregator.add_result(good)
    warnings = _aggregator_warnings(monkeypatch)

    aggregator.add_result({**good, field: value})
    recorded = aggregator.get_all_results()
    summary = aggregator.get_summary()
    category_stats = aggregator.get_category_stats()
    observer.flush_all()

    text = str(value)
    if field == "test_name":
        by_test = {"test-a": 1, text: 1}
        by_category = {"smoke": {"success": 2, "failure": 0}}
    else:
        by_test = {"test-a": 2}
        by_category = {
            "smoke": {"success": 1, "failure": 0},
            text: {"success": 1, "failure": 0},
        }
    assert [result[field] for result in recorded] == [good[field], text]
    assert summary["total_tests"] == 2
    assert summary["tests"] == list(by_test)
    assert category_stats == by_category
    # The flush wrote the whole file, then cleared the results
    written = json.loads((tmp_path / "storage_statistics.json").read_text())
    assert written["results_manager_stats"] == {
        "by_test": by_test,
        "by_category": by_category,
    }
    assert aggregator.get_all_results() == []
    label = "test name" if field == "test_name" else "category"
    assert len(warnings) == 1
    assert warnings[0].startswith(f"The {label} {value!r} of a result is not text")


@pytest.mark.parametrize(
    ("value", "text"),
    [
        pytest.param(_UnhashableText("test-b"), "test-b", id="text"),
        pytest.param(_UnhashableTextOfItself("test-b"), "test-b", id="text-of-itself"),
        pytest.param(_UnhashableNumber(3), "3", id="number"),
    ],
)
@pytest.mark.parametrize("field", ["test_name", "category"])
def test_a_name_or_category_that_cannot_be_hashed_is_recorded_as_its_text(
    tmp_path, monkeypatch, field, value, text
):
    observer = _storage_observer(tmp_path)
    aggregator = observer.results_manager.aggregator
    warnings = _aggregator_warnings(monkeypatch)

    aggregator.add_result({**_passed("test-a"), field: value})

    expected = {"test_name": "test-a", "category": "default", field: text}
    assert aggregator.get_all_results()[0][field] == text
    assert aggregator.get_summary()["total_tests"] == 1
    assert aggregator.get_summary()["tests"] == [expected["test_name"]]
    assert aggregator.get_category_stats() == {
        expected["category"]: {"success": 1, "failure": 0}
    }
    label = "test name" if field == "test_name" else "category"
    assert len(warnings) == 1
    assert warnings[0].startswith(f"The {label} {value!r} of a result cannot be hashed")
    assert "not text" not in warnings[0]
    observer.flush_all()
    assert aggregator.get_all_results() == []


@pytest.mark.parametrize("value", ["test-a", 3, 1.5, True, None])
def test_a_name_and_category_json_can_key_by_are_recorded_as_they_are(
    tmp_path, monkeypatch, value
):
    aggregator = _storage_observer(tmp_path).results_manager.aggregator
    warnings = _aggregator_warnings(monkeypatch)

    aggregator.add_result({"test_name": value, "category": value, "result": True})

    recorded = aggregator.get_all_results()[0]
    assert recorded["test_name"] is value
    assert recorded["category"] is value
    assert aggregator.get_summary()["tests"] == [value]
    assert list(aggregator.get_category_stats()) == [value]
    assert warnings == []


# Any one character may stand between an ISO timestamp's date and its time
@pytest.mark.parametrize(
    ("format_type", "timestamp", "lines"),
    [
        pytest.param(
            "html",
            "2026-01-02<10:11:12",
            [
                '      <td>a&lt;b&gt;&amp;"c"|d</td>',
                "      <td>2026-01-02&lt;10:11:12</td>",
            ],
            id="html",
        ),
        pytest.param(
            "md",
            "2026-01-02|10:11:12",
            [r'| a&lt;b>&amp;"c"\|d | ✅ Pass | 2026-01-02\|10:11:12 |'],
            id="md",
        ),
    ],
)
def test_an_export_escapes_the_test_name_and_the_timestamp(
    tmp_path, format_type, timestamp, lines
):
    results_manager = _storage_observer(tmp_path).results_manager
    results_manager.aggregator.add_result(
        {**_passed('a<b>&"c"|d'), "timestamp": timestamp}
    )

    exported = results_manager.export_results(
        format_type, filename=f"results.{format_type}"
    )

    written = (tmp_path / exported).read_text(encoding="utf-8").splitlines()
    assert [line for line in written if line in lines] == lines


_PLAIN_TIME = "2026-01-02T10:11:12"


@pytest.mark.parametrize(
    ("test_name", "timestamp", "cells"),
    [
        pytest.param(
            "a\\|b", _PLAIN_TIME, (r"a\\\|b", _PLAIN_TIME), id="backslash-before-a-bar"
        ),
        pytest.param("a\\", _PLAIN_TIME, (r"a\\", _PLAIN_TIME), id="backslash-last"),
        pytest.param("<b>x", _PLAIN_TIME, ("&lt;b>x", _PLAIN_TIME), id="tag"),
        pytest.param("a&b", _PLAIN_TIME, ("a&amp;b", _PLAIN_TIME), id="ampersand"),
        pytest.param("a&lt;b", _PLAIN_TIME, ("a&amp;lt;b", _PLAIN_TIME), id="entity"),
        pytest.param("a\nb", _PLAIN_TIME, ("a<br>b", _PLAIN_TIME), id="line-feed"),
        pytest.param(
            "a\r\nb\rc",
            _PLAIN_TIME,
            ("a<br>b<br>c", _PLAIN_TIME),
            id="carriage-returns",
        ),
        pytest.param(
            "a", "2026-01-02\n10:11:12", ("a", "2026-01-02<br>10:11:12"), id="timestamp"
        ),
        # Markdown's other marks stay as they are
        pytest.param(
            "test_a *1*", _PLAIN_TIME, ("test_a *1*", _PLAIN_TIME), id="other-marks"
        ),
    ],
)
def test_a_markdown_row_keeps_its_cells_whatever_they_hold(
    tmp_path, test_name, timestamp, cells
):
    results_manager = _storage_observer(tmp_path).results_manager
    results_manager.aggregator.add_result(
        {**_passed(test_name), "timestamp": timestamp}
    )

    exported = results_manager.export_results("md", filename="results.md")

    written = (tmp_path / exported).read_text(encoding="utf-8").splitlines()
    # The table's last line, so the row is on one line
    assert written[-1] == f"| {cells[0]} | ✅ Pass | {cells[1]} |"


def test_the_held_event_cap_writes_and_frees_performance_events(tmp_path):
    observer = _storage_observer(tmp_path, buffer_size=2, flush_interval=3600)

    for index in range(2):
        observer.on_event(
            MetricCollectedEvent(
                metric_name=f"metric-{index}", metric_type="counter", value=index
            )
        )

    # Each performance event reached performance_metrics.jsonl when it was stored
    assert len(_lines(tmp_path / "performance_metrics.jsonl")) == 2
    assert len(_lines(tmp_path / "events.jsonl")) == 2
    assert observer.event_categories["performance_metrics"] == []
    assert (
        observer.get_storage_statistics()["category_counts"]["performance_metrics"] == 2
    )


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("flush_interval", None),
        ("flush_interval", 0),
        ("flush_interval", "x"),
        ("buffer_size", None),
        ("buffer_size", 0),
        ("buffer_size", "x"),
    ],
)
@pytest.mark.parametrize("path_in_use", [False, True], ids=["new-path", "path-in-use"])
def test_a_refused_flush_setting_raises_before_the_observer_is_registered(
    tmp_path, setting, value, path_in_use
):
    if path_in_use:
        StorageObserver(storage_path=str(tmp_path), auto_backup=False)
    registered = StorageObserver.get_instance_count()

    with pytest.raises(ValueError, match=setting):
        StorageObserver(storage_path=str(tmp_path), **{setting: value})

    assert StorageObserver.get_instance_count() == registered


def test_the_constructor_keeps_both_settings_as_the_config_reads_them(tmp_path):
    observer = StorageObserver(
        storage_path=str(tmp_path),
        auto_backup=False,
        flush_interval="9",
        buffer_size=7.0,
    )

    assert observer.flush_interval == 9
    assert observer.buffer_size == 7
