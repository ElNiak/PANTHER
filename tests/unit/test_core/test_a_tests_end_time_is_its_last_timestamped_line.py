"""The report reads a test's end time from the last line of test.log that carries one.

A log record can span several lines: a message with line breaks, such as a
Docker Compose error that carries the command's output, or a record logged with
its traceback. Only the record's first line carries a timestamp, so the report
takes the test's end time from the last line that carries one, and the test
keeps its end time and duration when such a record ends its log.
"""

from datetime import datetime

import pytest

from panther.core.reporting.status_collector import StatusCollector

START = "2000-01-01 10:00:00 [INFO] - test_case - Test execution started\n"


def _read_test(tmp_path, log_text):
    """Write one test's test.log and return the report's reading of the test."""
    test_dir = tmp_path / "0_case"
    test_dir.mkdir()
    (test_dir / "test.log").write_text(log_text, encoding="utf-8")
    (result,) = StatusCollector(tmp_path).collect_experiment_summary().tests
    return result


@pytest.mark.parametrize(
    ("log_text", "end", "duration"),
    [
        pytest.param(
            START
            + "2000-01-01 10:00:07 [ERROR] - test_case_impl - Test 'case' failed\n"
            + "2000-01-01 10:00:09 [CRITICAL] - fast_fail - [DOCKER_RUNTIME] "
            + "CRITICAL: compose up failed (command=docker compose up, "
            + "returncode=1, stdout=, stderr=Container x  Creating\n"
            + "Error response from daemon: port is already allocated\n"
            + ")\n",
            "2000-01-01 10:00:09",
            9.0,
            id="a message with line breaks",
        ),
        pytest.param(
            START
            + "2000-01-01 10:00:04 [ERROR] - test_case_impl - Teardown failed\n"
            + "Traceback (most recent call last):\n"
            + '  File "teardown.py", line 1, in <module>\n'
            + "RuntimeError: boom\n",
            "2000-01-01 10:00:04",
            4.0,
            id="a traceback",
        ),
        pytest.param(
            "\x1b[32m"
            + START.rstrip("\n")
            + "\x1b[0m\n"
            + "\x1b[1;31m2000-01-01 10:00:06 [CRITICAL] - fast_fail - compose "
            + "up failed (stderr=one\ntwo\n)\x1b[0m\n",
            "2000-01-01 10:00:06",
            6.0,
            id="coloured records",
        ),
        pytest.param(
            START + "2000-01-01 10:00:03 [INFO] - test_case - Test completed\n",
            "2000-01-01 10:00:03",
            3.0,
            id="a one-line last record",
        ),
    ],
)
def test_the_end_time_is_the_last_line_that_carries_a_timestamp(
    tmp_path, log_text, end, duration
):
    """A last record on several lines keeps the test's end time and duration."""
    result = _read_test(tmp_path, log_text)

    assert result.start_time == datetime(2000, 1, 1, 10, 0, 0)
    assert result.end_time == datetime.strptime(end, "%Y-%m-%d %H:%M:%S")
    assert result.duration == duration
