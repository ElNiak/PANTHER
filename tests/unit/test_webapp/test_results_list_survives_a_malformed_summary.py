"""An experiment whose summary file is malformed is listed as having no summary.

The Results table, the dashboard's experiment count, the experiment detail and
its test list read each experiment's ``experiment_summary.json``. A summary
that cannot be read, is not valid JSON, is JSON but not an object, is nested
too deeply to parse, or is not UTF-8 counts as no summary: the experiment is
listed and counted with the status its other files give, its tests are the
folders on disk, a debug line names the file, and the experiments beside it are
still listed.

The file is read as UTF-8, with or without a byte-order mark, whatever the
host's own encoding. A status that is not text shows as ``unknown``. A test
list that is not one gives way to the folders on disk, and an entry of it that
names no test is left out. A total that is not a number gives way to the number
of test folders.

The list and the detail always give one status. Without a usable summary it is
worked out from the tests' logs once the experiment has its report; without a
report it is ``unknown``, as the run may still be going. A file named ``FAILED``
in the experiment's folder makes it ``failed``, whatever else the folder holds.

Working a status out reads all of an experiment's logs, so it is done once in a
process, whatever number of pages list it, until the report's size or one of its
times changes. The count does not do it at all.

A log or a report that cannot be read is left out of the detail. An output
directory inside a folder that cannot be entered gives an empty list.
"""

import importlib
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from panther.webapp.services.results import ResultsService
from panther.webapp.services.results.analytics_mixin import AnalyticsMixin

GOOD = "2026-01-15_10-00-00_good"
ODD = "2026-01-16_10-00-00_odd"
TEST = "quic_handshake"
# Python 3.10, 3.11 and 3.13 raise RecursionError at this depth. A parser without
# that limit, such as Python 3.15.2's, reads the file, and the deep-in-object cases
# then fail.
DEEP = b"[" * 100_000 + b"]" * 100_000

each_malformed_summary = pytest.mark.parametrize(
    "summary",
    [
        b'{"status": "comp',
        b"[1]",
        b'"x"',
        b'{"status": "\xff"}',
        DEEP,
        b'{"status": "completed", "extra": ' + DEEP + b"}",
    ],
    ids=[
        "truncated-json",
        "a-list",
        "a-string",
        "not-utf8",
        "deep-list",
        "deep-in-object",
    ],
)


def _experiment(output_dir, summary):
    """Create the odd experiment, with one test folder and this summary."""
    experiment = output_dir / ODD
    (experiment / TEST).mkdir(parents=True)
    (experiment / TEST / "test.log").write_text("")
    if not isinstance(summary, bytes):
        summary = json.dumps(summary).encode("utf-8")
    (experiment / "experiment_summary.json").write_bytes(summary)
    return experiment


def _statuses(output_dir):
    """Return the odd experiment's status in the list and in its detail."""
    service = ResultsService(str(output_dir))
    (row,) = service.list_experiments()
    return row["status"], service.get_experiment_detail(ODD)["status"]


@pytest.fixture
def host_encoding(monkeypatch):
    """Return a function that sets what a text read decodes with by default."""
    read_text = Path.read_text

    def set_encoding(host):
        def read_as_host(self, encoding=None, errors=None):
            return read_text(self, encoding=encoding or host, errors=errors)

        monkeypatch.setattr(Path, "read_text", read_as_host)

    return set_encoding


@pytest.fixture
def service_log(caplog):
    """Capture the results service's own log records, whatever propagates."""
    service_logger = logging.getLogger(ResultsService.__module__)
    caplog.set_level(logging.DEBUG, logger=service_logger.name)
    service_logger.addHandler(caplog.handler)
    yield caplog
    service_logger.removeHandler(caplog.handler)


@each_malformed_summary
def test_a_malformed_summary_counts_as_none(tmp_path, summary):
    good = tmp_path / GOOD
    (good / TEST).mkdir(parents=True)
    (good / TEST / "test.log").write_text("Test completed successfully\n")
    (good / "EXPERIMENT_REPORT.md").write_text("# report\n")
    odd = _experiment(tmp_path, summary)
    service = ResultsService(str(tmp_path))

    listed = [(e["name"], e["status"]) for e in service.list_experiments()]
    detail = service.get_experiment_detail(ODD)
    tests = [(t["name"], t["status"]) for t in service.list_tests(str(odd))]

    assert listed == [(ODD, "unknown"), (GOOD, "completed")]
    assert service.count_experiments() == 2
    assert (detail["status"], detail["test_count"]) == ("unknown", 1)
    assert tests == [(TEST, "unknown")]
    assert service.get_test_detail(str(odd), TEST)["info"] == {"name": TEST}


@each_malformed_summary
def test_the_debug_line_names_the_ignored_summary(tmp_path, service_log, summary):
    ignored = _experiment(tmp_path, summary) / "experiment_summary.json"

    ResultsService(str(tmp_path)).list_experiments()

    assert any(
        record.levelno == logging.DEBUG and str(ignored) in record.getMessage()
        for record in service_log.records
    )


def test_a_summary_that_cannot_be_read_counts_as_none(tmp_path):
    odd = _experiment(tmp_path, {})
    (odd / "experiment_summary.json").unlink()
    (odd / "experiment_summary.json").mkdir()
    service = ResultsService(str(tmp_path))

    assert _statuses(tmp_path) == ("unknown", "unknown")
    assert [t["name"] for t in service.list_tests(str(odd))] == [TEST]
    assert service.get_test_detail(str(odd), TEST)["info"] == {"name": TEST}


def test_an_error_that_is_not_the_files_is_not_hidden(tmp_path, monkeypatch):
    _experiment(tmp_path, {"status": "completed"})

    def out_of_memory(self, *args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(Path, "read_text", out_of_memory)

    with pytest.raises(MemoryError):
        ResultsService(str(tmp_path)).list_experiments()


def test_an_empty_summary_object_counts_as_none(tmp_path):
    odd = _experiment(tmp_path, {})

    assert _statuses(tmp_path) == ("unknown", "unknown")
    tests = ResultsService(str(tmp_path)).list_tests(str(odd))
    assert [t["name"] for t in tests] == [TEST]


@pytest.mark.parametrize("encoding", ["iso-8859-1", "ascii"])
def test_a_summary_reads_the_same_on_a_host_that_is_not_utf8(
    tmp_path, host_encoding, encoding
):
    message = "délai dépassé"
    summary = {
        "status": "failed",
        "tests": {"total": 3, "results": [{"name": TEST, "error_message": message}]},
    }
    odd = _experiment(tmp_path, json.dumps(summary, ensure_ascii=False).encode("utf-8"))
    host_encoding(encoding)
    service = ResultsService(str(tmp_path))

    detail = service.get_experiment_detail(ODD)

    assert _statuses(tmp_path) == ("failed", "failed")
    assert detail["test_count"] == 3
    assert [t["error_message"] for t in service.list_tests(str(odd))] == [message]


def test_a_summary_that_is_not_utf8_counts_as_none_on_a_latin_1_host(
    tmp_path, host_encoding
):
    _experiment(tmp_path, b'{"status": "\xff"}')
    host_encoding("iso-8859-1")

    assert _statuses(tmp_path) == ("unknown", "unknown")


def test_a_summary_with_a_byte_order_mark_is_read(tmp_path):
    _experiment(tmp_path, b'\xef\xbb\xbf{"status": "completed"}')

    assert _statuses(tmp_path) == ("completed", "completed")


@pytest.mark.parametrize("status", [b"null", b"5", b"NaN", b"true", b"[1]"])
def test_a_status_that_is_not_text_shows_as_unknown(tmp_path, status):
    _experiment(tmp_path, b'{"status": ' + status + b"}")

    assert _statuses(tmp_path) == ("unknown", "unknown")


def test_a_summary_with_no_status_shows_as_completed(tmp_path):
    _experiment(tmp_path, {"tests": {}})

    assert _statuses(tmp_path) == ("completed", "completed")


def test_a_failed_file_decides_when_the_summary_has_no_status(tmp_path):
    odd = _experiment(tmp_path, {"tests": {}})
    (odd / "FAILED").touch()

    assert _statuses(tmp_path) == ("failed", "failed")


def test_the_detail_reads_the_summary_once(tmp_path, monkeypatch):
    summary_json = _experiment(tmp_path, {"status": "completed"}).joinpath(
        "experiment_summary.json"
    )
    read_text = Path.read_text
    reads = []

    def counted(self, *args, **kwargs):
        reads.append(self)
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)

    ResultsService(str(tmp_path)).get_experiment_detail(ODD)

    assert reads.count(summary_json) == 1


@pytest.mark.parametrize(
    "tests",
    [
        [1],
        None,
        "x",
        {"results": None},
        {"results": 5},
        {"results": "x"},
        {"results": {TEST: "passed"}},
    ],
    ids=[
        "tests-a-list",
        "tests-null",
        "tests-a-string",
        "results-null",
        "results-a-number",
        "results-a-string",
        "results-an-object",
    ],
)
def test_a_malformed_test_list_gives_way_to_the_folders_on_disk(tmp_path, tests):
    odd = str(_experiment(tmp_path, {"status": "completed", "tests": tests}))
    service = ResultsService(str(tmp_path))

    listed = [(t["name"], t["status"]) for t in service.list_tests(odd)]

    assert listed == [(TEST, "unknown")]
    assert service.get_test_detail(odd, TEST)["info"] == {"name": TEST}


@pytest.mark.parametrize(
    "summary",
    [{"status": "completed"}, {"status": "completed", "tests": {"total": 0}}],
    ids=["no-tests-key", "no-results-key"],
)
def test_a_summary_without_a_test_list_lists_no_test(tmp_path, summary):
    odd = _experiment(tmp_path, summary)

    assert ResultsService(str(tmp_path)).list_tests(str(odd)) == []


def test_an_entry_that_names_no_test_is_left_out(tmp_path):
    results = [
        1,
        None,
        [TEST],
        {"status": "passed"},
        {"name": "", "status": "passed"},
        {"name": None, "status": "passed"},
        {"name": 5, "status": "passed"},
        {"name": TEST, "status": "passed"},
    ]
    odd = str(_experiment(tmp_path, {"tests": {"results": results}}))
    service = ResultsService(str(tmp_path))

    listed = [(t["name"], t["status"]) for t in service.list_tests(odd)]

    assert listed == [(TEST, "passed")]
    assert service.get_test_detail(odd, TEST)["info"]["status"] == "passed"


def test_the_first_entry_of_a_repeated_name_fills_the_detail(tmp_path):
    results = [{"name": TEST, "status": "passed"}, {"name": TEST, "status": "failed"}]
    odd = str(_experiment(tmp_path, {"tests": {"results": results}}))

    detail = ResultsService(str(tmp_path)).get_test_detail(odd, TEST)

    assert detail["info"]["status"] == "passed"


each_unusable_summary = pytest.mark.parametrize(
    "summary", [None, b'{"status": "comp', b"{}"], ids=["none", "truncated", "empty"]
)


def _run_without_a_summary(output_dir, summary, log):
    """Create the odd experiment with this test log and no usable summary."""
    experiment = _experiment(output_dir, summary or b"")
    if summary is None:
        (experiment / "experiment_summary.json").unlink()
    (experiment / TEST / "test.log").write_text(log)
    return experiment


@each_unusable_summary
@pytest.mark.parametrize("report", ["EXPERIMENT_REPORT.md", "report.md"])
@pytest.mark.parametrize(
    "log, status",
    [
        ("Test completed successfully\n", "completed"),
        ("10:00:00 - ERROR - it broke\n", "failed"),
        ("Aborted by user\n", "interrupted"),
        ("The service timed out\n", "timeout"),
        ("", "unknown"),
    ],
    ids=["completed", "failed", "interrupted", "timeout", "unknown"],
)
def test_a_report_without_a_summary_shows_how_the_tests_ended(
    tmp_path, summary, report, log, status
):
    odd = _run_without_a_summary(tmp_path, summary, log)
    (odd / report).write_text("# report\n")

    assert _statuses(tmp_path) == (status, status)


@each_unusable_summary
def test_without_a_report_the_status_stays_unknown(tmp_path, summary, monkeypatch):
    """The run may still be going, so the list does not read its logs either."""
    _run_without_a_summary(tmp_path, summary, "Test completed successfully\n")
    assert _statuses(tmp_path) == ("unknown", "unknown")

    def refuse(self, experiment_path):
        raise AssertionError("the list read the logs of a run without a report")

    monkeypatch.setattr(ResultsService, "get_experiment_summary", refuse)
    (row,) = ResultsService(str(tmp_path)).list_experiments()
    assert row["status"] == "unknown"


def test_a_report_whose_logs_cannot_be_collected_shows_as_unknown(
    tmp_path, monkeypatch
):
    odd = _run_without_a_summary(tmp_path, None, "Test completed successfully\n")
    (odd / "EXPERIMENT_REPORT.md").write_text("# report\n")
    monkeypatch.setattr(
        ResultsService, "get_experiment_summary", lambda self, experiment_path: None
    )

    assert _statuses(tmp_path) == ("unknown", "unknown")


@pytest.fixture
def collector():
    """Return the class that reads a run's logs."""
    # Imported here, not at file top, so it is the class the service imports,
    # even after a test that reloads panther.
    module = importlib.import_module("panther.core.reporting.status_collector")
    return module.StatusCollector


@pytest.fixture
def collected(collector, monkeypatch):
    """Return the folders whose logs are read, one entry for each reading."""
    collect = collector.collect_experiment_summary
    folders = []

    def count(self):
        folders.append(self.experiment_dir.name)
        return collect(self)

    monkeypatch.setattr(collector, "collect_experiment_summary", count)
    return folders


def _run_with_a_report(output_dir, log):
    """Create the odd experiment with this test log, a report and no summary."""
    experiment = _run_without_a_summary(output_dir, None, log)
    (experiment / "EXPERIMENT_REPORT.md").write_text("# report\n")
    return experiment


def _listed(output_dir):
    """Return the names and statuses a new page load lists."""
    rows = ResultsService(str(output_dir)).list_experiments()
    return [(row["name"], row["status"]) for row in rows]


def test_the_count_reads_no_log(tmp_path, collected):
    _run_with_a_report(tmp_path, "10:00:00 - ERROR - it broke\n")
    (tmp_path / "ivy-iut-1" / GOOD / TEST).mkdir(parents=True)
    (tmp_path / "ivy-iut-1" / GOOD / "report.md").write_text("# report\n")

    assert ResultsService(str(tmp_path)).count_experiments() == 2
    assert collected == []

    assert len(_listed(tmp_path)) == 2
    assert sorted(collected) == [GOOD, ODD]


@pytest.mark.parametrize("status", ["completed", ""], ids=["completed", "empty"])
def test_a_status_in_the_summary_needs_no_log(tmp_path, collected, status):
    odd = _experiment(tmp_path, {"status": status})
    (odd / TEST / "test.log").write_text("10:00:00 - ERROR - it broke\n")
    (odd / "EXPERIMENT_REPORT.md").write_text("# report\n")

    assert _statuses(tmp_path) == (status, status)
    assert collected == []


@pytest.mark.parametrize(
    "file_name", ["FAILED", "experiment_summary.json", "EXPERIMENT_REPORT.md"]
)
def test_the_count_and_the_list_agree_on_a_run_with_a_locked_file(tmp_path, file_name):
    """Such a link counts as no file, whatever the Python version."""
    output_dir = tmp_path / "outputs"
    odd = _run_without_a_summary(output_dir, None, "")
    (output_dir / GOOD).mkdir()
    (tmp_path / "locked").mkdir()
    (odd / file_name).symlink_to(tmp_path / "locked" / file_name)
    (tmp_path / "locked").chmod(0)
    try:
        if os.access(tmp_path / "locked", os.X_OK):
            pytest.skip("this user enters a mode-000 folder")
        listed = _listed(output_dir)
        assert ResultsService(str(output_dir)).count_experiments() == len(listed)
        assert listed == [(ODD, "unknown"), (GOOD, "unknown")]
    finally:
        (tmp_path / "locked").chmod(0o700)


def test_the_logs_of_a_run_are_read_for_the_first_list_only(tmp_path, collected):
    """Each page load makes a new service, so the service cannot keep them."""
    _run_with_a_report(tmp_path, "10:00:00 - ERROR - it broke\n")

    for _ in range(3):
        assert _listed(tmp_path) == [(ODD, "failed")]

    assert collected == [ODD]


def test_the_list_and_the_window_share_a_status_worked_out_once(tmp_path, collected):
    """The window reads the logs for its other tabs, not for the status."""
    odd = _run_with_a_report(tmp_path, "10:00:00 - ERROR - it broke\n")
    assert _listed(tmp_path) == [(ODD, "failed")]
    (odd / TEST / "test.log").write_text("Test completed successfully\n")

    detail = ResultsService(str(tmp_path)).get_experiment_detail(ODD)

    assert detail["status"] == "failed"
    assert _listed(tmp_path) == [(ODD, "failed")]


def _let_reports_look(monkeypatch, change):
    """Give each look at a report the stat fields that this function returns."""
    look = Path.stat

    def look_changed(self, **kwargs):
        found = look(self, **kwargs)
        if self.name != "EXPERIMENT_REPORT.md":
            return found
        fields = {name: getattr(found, name) for name in dir(found) if "st_" in name}
        return SimpleNamespace(**{**fields, **change(fields)})

    monkeypatch.setattr(Path, "stat", look_changed)


@pytest.mark.parametrize("step", [1, -1], ids=["up", "down"])
@pytest.mark.parametrize("field", ["st_size", "st_mtime_ns", "st_ctime_ns"])
@pytest.mark.parametrize("same_service", [True, False], ids=["same-page", "new-page"])
def test_a_report_of_another_size_or_time_has_the_logs_read_again(
    tmp_path, monkeypatch, field, step, same_service
):
    """Every write moves the change time, so one field alone changes only here."""
    odd = _run_with_a_report(tmp_path, "10:00:00 - ERROR - it broke\n")
    service = ResultsService(str(tmp_path))
    assert [row["status"] for row in service.list_experiments()] == ["failed"]
    (odd / TEST / "test.log").write_text("Test completed successfully\n")
    _let_reports_look(monkeypatch, lambda fields: {field: fields[field] + step})
    if not same_service:
        service = ResultsService(str(tmp_path))
    assert service.get_experiment_detail(ODD)["status"] == "completed"

    assert _listed(tmp_path) == [(ODD, "completed")]


def test_a_report_with_another_mode_has_the_logs_read_again(tmp_path):
    """So a run whose files are repaired with chmod or chown needs no restart."""
    odd = _run_with_a_report(tmp_path, "10:00:00 - ERROR - it broke\n")
    report = odd / "EXPERIMENT_REPORT.md"
    before = report.stat()
    assert _listed(tmp_path) == [(ODD, "failed")]
    (odd / TEST / "test.log").write_text("Test completed successfully\n")

    # The clock of a file system can stand still for some milliseconds.
    while report.stat().st_ctime_ns == before.st_ctime_ns:
        os.chmod(report, 0o600)

    assert report.stat().st_mtime_ns == before.st_mtime_ns
    assert _listed(tmp_path) == [(ODD, "completed")]


def test_a_report_rewritten_while_the_logs_are_read_has_them_read_again(
    tmp_path, collector, monkeypatch
):
    """The status found belongs to the report as it was before the reading."""
    odd = _run_with_a_report(tmp_path, "10:00:00 - ERROR - it broke\n")
    collect = collector.collect_experiment_summary

    def collect_and_rewrite(self):
        summary = collect(self)
        (odd / TEST / "test.log").write_text("Test completed successfully\n")
        (odd / "EXPERIMENT_REPORT.md").write_text("# the report of a second run\n")
        return summary

    monkeypatch.setattr(collector, "collect_experiment_summary", collect_and_rewrite)

    assert _listed(tmp_path) == [(ODD, "failed")]
    assert _listed(tmp_path) == [(ODD, "completed")]


def test_a_page_left_open_shows_one_reading_of_a_run(tmp_path, collected):
    """Its summary is of the reading its status comes from, or a later one."""
    odd = _run_with_a_report(tmp_path, "10:00:00 - ERROR - it broke\n")
    open_page = ResultsService(str(tmp_path))
    assert [row["status"] for row in open_page.list_experiments()] == ["failed"]
    (odd / TEST / "test.log").write_text("Test completed successfully\n")
    (odd / "EXPERIMENT_REPORT.md").write_text("# the report of a second run\n")
    assert _listed(tmp_path) == [(ODD, "completed")]

    for _ in range(2):
        detail = open_page.get_experiment_detail(ODD)
        assert detail["status"] == detail["core_summary"]["status"] == "completed"
        counts = open_page.get_aggregate_stats(detail["path"])
        assert (counts["passed"], counts["failed"]) == (1, 0)

    # One reading for each list, and one for both looks at the window.
    assert collected == [ODD] * 3


def test_runs_of_one_relative_name_in_two_places_are_told_apart(tmp_path, monkeypatch):
    for place, log in [
        ("a", "10:00:00 - ERROR - it broke\n"),
        ("b", "Test completed successfully\n"),
    ]:
        _run_with_a_report(tmp_path / place / "outputs", log)
    same_times = {"st_mtime_ns": 10**18, "st_ctime_ns": 10**18}
    _let_reports_look(monkeypatch, lambda fields: same_times)
    listed = []

    for place in ["a", "b"]:
        monkeypatch.chdir(tmp_path / place)
        listed += _listed("outputs")

    assert listed == [(ODD, "failed"), (ODD, "completed")]


def test_a_failed_reading_is_kept_and_its_warning_names_the_run(
    tmp_path, collector, service_log, monkeypatch
):
    """A list that tried again would read the logs, and warn, at each page load."""
    holder = "iut\n1"
    odd = _run_with_a_report(tmp_path / holder, "Test completed successfully\n")
    collected = []

    def fail(self):
        collected.append(self.experiment_dir.name)
        raise RuntimeError("no reading")

    monkeypatch.setattr(collector, "collect_experiment_summary", fail)
    analytics_logger = logging.getLogger(AnalyticsMixin.__module__)
    service_log.set_level(logging.DEBUG, logger=analytics_logger.name)
    monkeypatch.setattr(analytics_logger, "handlers", [service_log.handler])
    monkeypatch.setattr(analytics_logger, "propagate", False)

    for _ in range(3):
        assert _listed(tmp_path) == [(f"{holder}/{ODD}", "unknown")]

    assert collected == [ODD]
    (warning,) = [
        record.getMessage()
        for record in service_log.records
        if record.name == analytics_logger.name and record.levelno == logging.WARNING
    ]
    # The warning stays one line, whatever the folder's name holds.
    assert ascii(str(odd)) in warning


@pytest.mark.parametrize("fate", ["deleted", "locked"])
def test_a_run_that_goes_away_while_the_logs_are_read_costs_only_its_status(
    tmp_path, collector, monkeypatch, fate
):
    """Reading the logs of the runs before it can take minutes."""
    good = tmp_path / GOOD
    (good / TEST).mkdir(parents=True)
    (good / TEST / "test.log").write_text("Test completed successfully\n")
    (good / "EXPERIMENT_REPORT.md").write_text("# report\n")
    _run_with_a_report(tmp_path, "10:00:00 - ERROR - it broke\n")
    collect = collector.collect_experiment_summary
    folders = []

    def collect_and_lose_the_next(self):
        folders.append(self.experiment_dir.name)
        if fate == "deleted":
            (good / "EXPERIMENT_REPORT.md").unlink()
        else:
            good.chmod(0)
        return collect(self)

    monkeypatch.setattr(
        collector, "collect_experiment_summary", collect_and_lose_the_next
    )
    try:
        listed = _listed(tmp_path)
        if folders and fate == "locked" and os.access(good, os.X_OK):
            pytest.skip("this user enters a mode-000 folder")
    finally:
        good.chmod(0o700)

    assert listed == [(ODD, "failed"), (GOOD, "unknown")]
    assert folders == [ODD]


@pytest.mark.parametrize("report", [True, False], ids=["report", "no-report"])
@pytest.mark.parametrize(
    "summary",
    [None, b'{"status": "comp', b"{}", b'{"status": "completed"}', b'{"status": 5}'],
    ids=["none", "truncated", "empty", "sound", "status-a-number"],
)
def test_a_failed_file_marks_the_run_as_failed(tmp_path, summary, report):
    odd = _run_without_a_summary(tmp_path, summary, "Test completed successfully\n")
    if report:
        (odd / "EXPERIMENT_REPORT.md").write_text("# report\n")
    (odd / "FAILED").touch()

    assert _statuses(tmp_path) == ("failed", "failed")


def test_a_status_holds_no_character_the_page_cannot_send(tmp_path):
    """JSON can spell half of a character pair, which no UTF-8 text can hold."""
    _experiment(tmp_path, b'{"status": "a\\ud800b"}')

    assert _statuses(tmp_path) == ("a?b", "a?b")


@pytest.mark.parametrize(
    "total, count",
    [
        (b"3", 3),
        (b"0", 0),
        (b'"many"', 2),
        (b"null", 2),
        (b"true", 2),
        (b"[3]", 2),
        (b"NaN", 2),
        (b"Infinity", 2),
    ],
    ids=["three", "zero", "text", "null", "true", "a-list", "nan", "infinity"],
)
def test_a_total_that_is_not_a_number_gives_way_to_the_folders(tmp_path, total, count):
    odd = _experiment(tmp_path, b'{"tests": {"total": ' + total + b"}}")
    (odd / "second").mkdir()
    (odd / "second" / "test.log").write_text("")

    detail = ResultsService(str(tmp_path)).get_experiment_detail(ODD)

    assert detail["test_count"] == count


@pytest.mark.parametrize(
    "file_name, key",
    [("experiment.log", "log_content"), ("EXPERIMENT_REPORT.md", "report_content")],
    ids=["log", "report"],
)
def test_a_detail_opens_without_a_file_it_cannot_read(
    tmp_path, service_log, file_name, key
):
    odd = _experiment(tmp_path, {"status": "completed"})
    kept = {"experiment.log": "a line", "EXPERIMENT_REPORT.md": "a report"}
    for name, text in kept.items():
        (odd / name).write_text(text)
    (odd / file_name).chmod(0)
    if os.access(odd / file_name, os.R_OK):
        pytest.skip("this user reads a mode-000 file")

    detail = ResultsService(str(tmp_path)).get_experiment_detail(ODD)

    shown = [detail["log_content"], detail["report_content"]]
    assert detail[key] is None
    assert [text for text in shown if text] == [
        text for name, text in kept.items() if name != file_name
    ]
    assert any(
        record.levelno == logging.WARNING
        and str(odd / file_name) in record.getMessage()
        for record in service_log.records
    )


def test_an_output_directory_in_a_locked_folder_gives_an_empty_list(tmp_path):
    output_dir = tmp_path / "locked" / "outputs"
    (output_dir / GOOD).mkdir(parents=True)
    (tmp_path / "locked").chmod(0)
    try:
        if os.access(tmp_path / "locked", os.X_OK):
            pytest.skip("this user enters a mode-000 folder")
        service = ResultsService(str(output_dir))
        assert service.list_experiments() == []
        assert service.count_experiments() == 0
    finally:
        (tmp_path / "locked").chmod(0o700)


def test_a_refused_look_at_the_output_directory_is_a_warning(
    tmp_path, service_log, monkeypatch
):
    look = os.stat

    def refuse(path, *args, **kwargs):
        if str(path) == str(tmp_path):
            raise PermissionError(13, "Permission denied", str(path))
        return look(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", refuse)

    assert ResultsService(str(tmp_path)).list_experiments() == []
    records = {id(record): record for record in service_log.records}
    (warning,) = [
        r.getMessage() for r in records.values() if r.levelno == logging.WARNING
    ]
    assert str(tmp_path) in warning
