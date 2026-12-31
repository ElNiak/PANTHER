"""The end of a run reads its experiment.log once, a line at a time.

The report's facts come from the log, which can be long, and a run asks for them
twice: for the one-line summary, which it then writes to that log, and for the
reports. The second time only the lines added since are read, and the facts are
those of the whole file.
"""

import json
import os
import sys
import tracemalloc
from datetime import datetime

import pytest

from panther.core.reporting import status_collector
from panther.core.reporting.experiment_reporter import ExperimentReporter
from panther.core.reporting.status_collector import StatusCollector

START = "2026-01-02 03:04:05 [INFO] - manager - start\n"
SUMMARY = "2026-01-02 04:05:06 [INFO] - analysis - Experiment Summary: done\n"
CATEGORIES = [
    "DOCKER_BUILD",
    "SERVICE_START",
    "NETWORK_SETUP",
    "TIMEOUT",
    "RESOURCE",
    "CASCADE",
]
TERMINATIONS = [
    "Critical error, terminating experiment",
    "Error cascade detected",
    "Fast-fail terminating",
    "Experiment terminated due to fast-fail",
]
FAILURES = [
    "Plugin validation failed",
    "Plugin loading failed",
    "DOCKER build failed",
    "Service start failed",
    "Initialization failed",
    "Critical error",
    "EXPERIMENT failed",
    "Finished_Early",
]


class _Watched:
    """An open file that notes each line it gives and each reading without a limit."""

    def __init__(self, file, lines, whole):
        self._file, self._lines, self._whole = file, lines, whole

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self._file.close()

    def __iter__(self):
        for line in self._file:
            self._lines.append(line)
            yield line

    def fileno(self):
        return self._file.fileno()

    def seek(self, *place):
        return self._file.seek(*place)

    def read(self, size=-1):
        if size is None or size < 0:
            self._whole.append("read")
        return self._file.read(size)

    def readlines(self):
        self._whole.append("readlines")
        return self._file.readlines()


@pytest.fixture
def readings(monkeypatch):
    """Watch the collector's readings of experiment.log."""
    seen = {"opened": 0, "lines": [], "whole": []}

    def watched_open(path, *args, **kwargs):
        file = open(path, *args, **kwargs)
        if os.path.basename(path) != "experiment.log":
            return file
        seen["opened"] += 1
        return _Watched(file, seen["lines"], seen["whole"])

    monkeypatch.setattr(status_collector, "open", watched_open, raising=False)
    return seen


def _folder(tmp_path, log, with_test=True):
    """Make an experiment folder with this log, and return the log's path."""
    if with_test:
        test = tmp_path / "0_test"
        test.mkdir()
        (test / "test.log").write_text(START + "Test completed successfully\n")
    path = tmp_path / "experiment.log"
    path.write_bytes(log.encode() if isinstance(log, str) else log)
    return path


def _append(path, text):
    """Add text to the log as its file handler does."""
    with open(path, "ab") as log:
        log.write(text.encode() if isinstance(text, str) else text)


# Without a test's folder the log also says whether the run failed
@pytest.mark.parametrize("with_test", [True, False])
def test_a_run_reads_each_line_of_its_log_once(tmp_path, readings, with_test):
    lines = ["Using a.yaml\n", "Docker build failed\n", *["a line\n"] * 500]
    log = _folder(tmp_path, START + "".join(lines), with_test)
    reporter = ExperimentReporter(tmp_path)

    assert reporter.generate_quick_summary()
    _append(log, SUMMARY)
    assert reporter.generate_reports() == {"json": True, "markdown": True}

    assert readings["whole"] == []
    # Once for all, and once more for the line written in between
    assert readings["opened"] == 2
    assert len(readings["lines"]) == 504
    summary = json.loads((tmp_path / "experiment_summary.json").read_text())
    assert summary["status"] == ("completed" if with_test else "failed")
    assert summary["configuration_file"] == "a.yaml"
    assert summary["duration_seconds"] == 3661
    assert summary["resources"]["total_log_size_mb"] * 2**20 == sum(
        path.stat().st_size for path in tmp_path.rglob("*.log")
    )


def test_a_log_that_did_not_change_is_not_opened_again(tmp_path, readings):
    _folder(tmp_path, START)
    collector = StatusCollector(tmp_path)

    first = collector.collect_experiment_summary()

    assert collector.collect_experiment_summary() == first
    assert readings["opened"] == 1


def _looks(folder):
    """Count the searches and the changes to lower case that one collection makes."""
    looks = []

    def note(frame, event, function):
        if event == "c_call" and function.__name__ in ("search", "lower"):
            looks.append(function.__name__)

    collector = StatusCollector(folder)
    before = sys.getprofile()
    sys.setprofile(note)
    try:
        collector.collect_experiment_summary()
    finally:
        sys.setprofile(before)
    return len(looks)


@pytest.mark.parametrize(
    "line, as_cheap_as",
    [
        # Else a long line is searched again for each blank line after it
        ("\n", ""),
        (" = :\n", ""),
        ("\u2713 done\n", "v done\n"),
    ],
)
def test_a_line_costs_no_search_that_cannot_find_anything(tmp_path, line, as_cheap_as):
    log = _folder(tmp_path, START)
    StatusCollector(tmp_path).collect_experiment_summary()
    counts = []
    for middle in (as_cheap_as, line):
        text = START + "a long line\n" + middle * 50 + START
        log.write_text(text, encoding="utf-8")
        counts.append(_looks(tmp_path))

    assert counts[0] == counts[1] > 0


@pytest.mark.parametrize(
    "before, added, category",
    [
        ("error_category=CASCADE\n", "error_category=TIMEOUT\n", "TIMEOUT"),
        ("error_category=TIMEOUT\n", "error_category=CASCADE\n", "TIMEOUT"),
        ("error_category\n", "\n = \nCASCADE\n", "CASCADE"),
        # A line that was cut off when it was read is read again when it grew
        ("error_category=TIMEOUT", "S\n", None),
        ("error_category=TIME", "OUT\n", "TIMEOUT"),
        # The long s, which lower() leaves as it is
        ("error_category=re\u017f", "ource\n", "RESOURCE"),
        ("caf\u00e9 error_category=TIMEOUT\n".encode()[:4], b"\xa9\n", None),
        pytest.param(
            "x" * 100_000 + " error_category\n" + "\n \n=\n" * 20,
            "\nTIMEOUT\n",
            "TIMEOUT",
            id="a_long_line_then_blank_ones",
        ),
    ],
)
def test_lines_added_later_count_as_if_all_were_read_at_once(
    tmp_path, before, added, category
):
    log = _folder(tmp_path, before)
    collector = StatusCollector(tmp_path)
    collector.collect_experiment_summary()

    _append(log, added)

    fast_fail = collector.collect_experiment_summary().fast_fail
    assert fast_fail.error_category == category
    assert fast_fail == StatusCollector(tmp_path).collect_experiment_summary().fast_fail


@pytest.mark.parametrize("log", ["error_category=CASCADE\nx\n", "x\n", "y\n" * 20])
def test_a_log_written_anew_is_read_from_its_start(tmp_path, log):
    path = _folder(tmp_path, "error_category=TIMEOUT\nx\nz\n")
    collector = StatusCollector(tmp_path)
    collector.collect_experiment_summary()

    path.write_text(log)

    category = collector.collect_experiment_summary().fast_fail.error_category
    assert category == ("CASCADE" if "CASCADE" in log else None)


def test_another_file_with_the_same_last_line_is_read_from_its_start(tmp_path):
    path = _folder(tmp_path, "error_category=TIMEOUT\nx\n")
    collector = StatusCollector(tmp_path)
    collector.collect_experiment_summary()

    other = tmp_path / "other"
    other.write_text("error_category=CASCADE\nx\ny\n")
    other.replace(path)

    fast_fail = collector.collect_experiment_summary().fast_fail
    assert fast_fail.error_category == "CASCADE"


@pytest.mark.parametrize("words", [CATEGORIES, TERMINATIONS])
@pytest.mark.parametrize("backwards", [False, True])
def test_the_order_of_the_words_decides_not_that_of_the_lines(
    tmp_path, words, backwards
):
    lines = [f"error_category={w}" if words is CATEGORIES else w for w in words]
    path = _folder(tmp_path, "")
    for number, word in enumerate(words):
        left = lines[number:]
        path.write_text("\n".join(left[::-1] if backwards else left))

        fast_fail = StatusCollector(tmp_path).collect_experiment_summary().fast_fail

        found = fast_fail.error_category if words is CATEGORIES else fast_fail.reason
        assert found == word


@pytest.mark.parametrize(
    "log, config_file",
    [
        ("Loading\na.yaml\n", "a.yaml"),
        ("Loading:\n \n:\n\ta.yml\n", "a.yml"),
        ("Loading\r\n\r\na.yaml\r\n", "a.yaml"),
        ("Loading\nword\na.yaml\nUsing b.yaml\n", "b.yaml"),
        ("Loading\n=\na.yaml\n", None),
        ("Using one.yaml\nLoading two.yaml\n", "one.yaml"),
        ("see experiment_config.yaml\n", "experiment_config.yaml"),
        ("see experiment_config.yaml\nUsing b.yaml\n", "b.yaml"),
        pytest.param(
            "x" * 100_000 + " Loading\n" + "\n \n:\n" * 20 + "a.yaml\n",
            "a.yaml",
            id="a_long_line_then_blank_ones",
        ),
    ],
)
def test_a_name_on_a_later_line_than_its_key_is_found(tmp_path, log, config_file):
    _folder(tmp_path, log)

    summary = StatusCollector(tmp_path).collect_experiment_summary()

    assert summary.configuration_file == config_file


@pytest.mark.parametrize(
    "line, test_level",
    [("test_level=True", True), ("test_level=true", True), ("test_level=False", False)],
)
def test_the_control_of_single_tests_is_read(tmp_path, line, test_level):
    _folder(tmp_path, f"{START}{line}\nx\n")

    summary = StatusCollector(tmp_path).collect_experiment_summary()

    assert summary.fast_fail.test_level is test_level


@pytest.mark.parametrize("text", [*FAILURES, *map(str.lower, FAILURES), "all is well"])
def test_a_run_without_tests_failed_if_its_log_says_so(tmp_path, text):
    _folder(tmp_path, f"{START}so: {text}.\nx\n", with_test=False)

    summary = StatusCollector(tmp_path).collect_experiment_summary()

    assert summary.status.value == ("unknown" if "well" in text else "failed")


@pytest.mark.parametrize("text, status", [(FAILURES[0], "failed"), ("", "unknown")])
def test_a_byte_that_is_no_text_does_not_hide_a_failure(tmp_path, text, status):
    """A run without tests keeps its summary, and the status that its log tells."""
    log = START.encode() + b"caf\xe9\n" + text.encode() + b"\n"
    _folder(tmp_path, log, with_test=False)

    summary = StatusCollector(tmp_path).collect_experiment_summary()

    assert summary.status.value == status


# Letters that count as an s or an i where case is ignored, but have another
# lower case
@pytest.mark.parametrize(
    "text",
    [
        "fa\u017ft-fail terminating",
        "Fast-fail term\u0131nating",
        "FAST-FAIL TERM\u0130NATING",
    ],
)
def test_a_termination_text_with_a_foreign_s_or_i_is_found(tmp_path, text):
    _folder(tmp_path, f"{START}{text}\nx\n")

    summary = StatusCollector(tmp_path).collect_experiment_summary()

    assert summary.fast_fail.triggered and summary.fast_fail.reason == text


@pytest.mark.parametrize(
    "end, seconds",
    [
        ("", 3661),
        ("\n \n\t\n", 3661),
        # Not the last line: the file's own time counts
        ("no time\n", 60),
        ("====\n", 60),
        ("\rno time\n", 60),
    ],
)
def test_the_end_is_the_time_in_the_last_line_that_is_not_blank(tmp_path, end, seconds):
    line = SUMMARY.rstrip("\n") if end.startswith("\r") else SUMMARY
    log = _folder(tmp_path, START + line + end)
    changed = datetime(2026, 1, 2, 3, 5, 5).timestamp()
    os.utime(log, (changed, changed))

    summary = StatusCollector(tmp_path).collect_experiment_summary()

    assert summary.duration.total_seconds() == seconds


# The last one ends in the middle of a character
@pytest.mark.parametrize("bad", [b"x\xffy\n", b"\xf0\x9f\n", b"\xf0\x9f\x98"])
def test_a_byte_that_is_no_text_hides_no_other_line(tmp_path, bad, caplog, monkeypatch):
    _folder(tmp_path, START.encode() + b"Using a.yaml\n" + bad)
    collector = StatusCollector(tmp_path)
    monkeypatch.setattr(collector.logger, "propagate", True)

    summary = collector.collect_experiment_summary()

    assert summary.start_time == datetime(2026, 1, 2, 3, 4, 5)
    assert summary.configuration_file == "a.yaml"
    assert [r for r in caplog.records if r.name == collector.logger.name] == []


def test_a_bad_byte_late_in_a_long_log_costs_no_copy_of_the_log(tmp_path):
    size = 4_000_000
    log = _folder(tmp_path, START + ("x" * 999 + "\n") * (size // 1000))
    StatusCollector(tmp_path).collect_experiment_summary()
    _append(log, b"\xff\n")
    collector = StatusCollector(tmp_path)

    tracemalloc.start()
    try:
        summary = collector.collect_experiment_summary()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert summary.start_time is not None
    assert peak < size / 4
