"""A failed Docker command keeps the end of its output, where the error is.

Docker and Compose print the error that stopped them last, so
``DockerComposeException`` keeps the last 500 characters of stdout and stderr,
and ``execute_with_logging`` logs the last lines of stderr at ERROR when the
command fails, besides writing all of it to its file. That record keeps at most
the last 2,000 characters of those lines and says when it cut them; stderr with
nothing but whitespace logs no record.
"""

import logging
import subprocess
from unittest.mock import patch

import pytest

from panther.core.exceptions.fast_fail import DockerComposeException
from panther.plugins.environments.network_environment.mixins import (
    SubprocessExecutorMixin,
)

SUBPROCESS_RUN = (
    "panther.plugins.environments.network_environment.mixins."
    "subprocess_executor.subprocess.run"
)
COMPOSE_UP = ["docker", "compose", "up", "-d"]
DAEMON_ERROR = "Error response from daemon: failed to set up container networking"


def _output(first_line, last_line):
    """Return 50 lines of output: a first line, filler, and a last line."""
    filler = [f"step {n}: pulling layers and creating volumes" for n in range(48)]
    return "\n".join([first_line, *filler, last_line]) + "\n"


class _RecordingHandler(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        """Accept records at every level."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Store the record."""
        self.records.append(record)


class _Executor(SubprocessExecutorMixin):
    """The mixin on an object with a logger, as a network environment has."""

    def __init__(self, logger):
        """Log to ``logger``."""
        self.logger = logger


@pytest.fixture
def executor_records():
    """Yield an executor and the records its logger emits.

    In this suite caplog did not receive this logger's records, so the
    handler is attached to the executor's own logger instead.
    """
    logger = logging.getLogger("test_failure_output_keeps_the_tail")
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    handler = _RecordingHandler()
    logger.addHandler(handler)
    try:
        yield _Executor(logger), handler.records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def test_the_exception_keeps_the_end_of_stderr_and_stdout():
    """The context holds the last 500 characters of each stream."""
    stderr = _output("STDERR-HEAD", DAEMON_ERROR)
    stdout = _output("STDOUT-HEAD", "STDOUT-TAIL")

    error = DockerComposeException("failed", " ".join(COMPOSE_UP), 1, stdout, stderr)

    assert error.context["stderr"] == stderr[-500:]
    assert error.context["stdout"] == stdout[-500:]
    assert DAEMON_ERROR in error.context["stderr"]
    assert "STDERR-HEAD" not in error.context["stderr"]
    assert "STDOUT-TAIL" in error.context["stdout"]
    assert "STDOUT-HEAD" not in error.context["stdout"]


def test_short_and_empty_output_is_kept_whole():
    """Output of 500 characters or less is kept as it is."""
    error = DockerComposeException("failed", "docker compose up", 1, "out", "")

    assert error.context["stdout"] == "out"
    assert error.context["stderr"] == ""


def test_a_failed_command_logs_the_last_lines_of_stderr(tmp_path, executor_records):
    """The ERROR lines carry stderr's last line and not its first."""
    executor, records = executor_records
    stderr = _output("STDERR-HEAD", DAEMON_ERROR)
    failed = subprocess.CompletedProcess(COMPOSE_UP, 1, "", stderr)

    with patch(SUBPROCESS_RUN, return_value=failed):
        with pytest.raises(DockerComposeException) as raised:
            executor.execute_with_logging(
                COMPOSE_UP,
                stdout_file=str(tmp_path / "logs" / "up.stdout.log"),
                stderr_file=str(tmp_path / "logs" / "up.stderr.log"),
            )

    errors = "\n".join(r.getMessage() for r in records if r.levelno == logging.ERROR)
    assert DAEMON_ERROR in errors
    assert "STDERR-HEAD" not in errors
    assert (tmp_path / "logs" / "up.stderr.log").read_text() == stderr
    assert DAEMON_ERROR in raised.value.context["stderr"]


def _run_failing(executor, tmp_path, stderr):
    """Run a compose command that fails with ``stderr``; return its exception."""
    failed = subprocess.CompletedProcess(COMPOSE_UP, 1, "", stderr)
    with patch(SUBPROCESS_RUN, return_value=failed):
        with pytest.raises(DockerComposeException) as raised:
            executor.execute_with_logging(
                COMPOSE_UP,
                stdout_file=str(tmp_path / "up.stdout.log"),
                stderr_file=str(tmp_path / "up.stderr.log"),
            )
    return raised.value


def test_one_huge_stderr_line_is_cut_to_its_last_characters(tmp_path, executor_records):
    """The ERROR record keeps the last 2,000 characters and says it cut them."""
    executor, records = executor_records
    stderr = "#7 " + "=" * 200_000 + " " + DAEMON_ERROR + "\n"

    _run_failing(executor, tmp_path, stderr)

    [record] = [r for r in records if r.levelno == logging.ERROR]
    _, header, tail = record.getMessage().split("\n", 2)
    assert len(tail) == 2000
    assert tail == stderr.rstrip()[-2000:]
    assert tail.endswith(DAEMON_ERROR)
    assert "2000 characters" in header
    assert (tmp_path / "up.stderr.log").read_text() == stderr


def test_whitespace_only_stderr_logs_no_error_record(tmp_path, executor_records):
    """Stderr of blank lines has no last lines to show, so no record is logged."""
    executor, records = executor_records

    raised = _run_failing(executor, tmp_path, "  \n\n\t\n")

    assert raised.context["returncode"] == 1
    assert not [r for r in records if r.levelno >= logging.ERROR]


def test_a_successful_command_logs_no_error(tmp_path, executor_records):
    """A command that exits 0 logs nothing at ERROR, whatever its stderr."""
    executor, records = executor_records
    done = subprocess.CompletedProcess(COMPOSE_UP, 0, "", "Container web Started\n")

    with patch(SUBPROCESS_RUN, return_value=done):
        executor.execute_with_logging(
            COMPOSE_UP,
            stdout_file=str(tmp_path / "up.stdout.log"),
            stderr_file=str(tmp_path / "up.stderr.log"),
        )

    assert records, "the executor's logger recorded nothing"
    assert not [r for r in records if r.levelno >= logging.ERROR]
