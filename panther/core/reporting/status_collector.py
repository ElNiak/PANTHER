"""Status collector for aggregating experiment and test results.

This module provides functionality to collect and aggregate test results,
execution times, failure information, and resource usage from experiment outputs.
"""

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Dict, List, Optional, Set, Tuple

from panther.plugins.environments.network_environment.link_safe_copy import (
    RefusedPlaceError,
    names_below,
    opener_below,
)

from .path_guard import PathGuard, PathState, path_state

if TYPE_CHECKING:
    from panther.core.exceptions.fast_fail import FastFailHandler

# Pattern to strip ANSI escape sequences from log content
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")

# What a log line begins with: its date, then its level in square brackets, with
# any other bracketed field between the two. A dash may follow each of them. A
# line that has neither matches with an empty prefix.
_DASH = r"(?:\s+-(?=\s|$))?\s*"
_LOG_PREFIX = re.compile(
    r"\s*(?:(?P<date>\[?\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:[.,]\d+)?\]?)"
    rf"{_DASH})?(?:(?:\[[^\]]*\]\s*)*?"
    rf"(?P<level>\[\s*(?:TRACE|DEBUG|INFO|WARNING|ERROR|CRITICAL)\s*\]){_DASH})?"
)

# How much of a long cause the reports give, from its start and from its end. The
# error of a failed image build stands up to 9500 characters before the end of
# Docker's output, ahead of a stack trace. A cause no longer than both is whole
CAUSE_START_CHARS = 2000
CAUSE_END_CHARS = 10000


def _shown_cause(text: str, where: str) -> str:
    """Return the cause of a failure as the summary and the reports show it.

    Colour codes are left out, and a character that UTF-8 cannot hold is written
    as its escape. Nothing else is taken out, a password that the error quotes
    neither. A text longer than ``CAUSE_START_CHARS`` and ``CAUSE_END_CHARS``
    together keeps that much of its two ends: an error often names what to repair
    last. Between them stands how much is left out and where all of it is.

    Args:
        text: The whole cause.
        where: The file that holds it, from the experiment's folder.

    Returns:
        The text to show.
    """
    shown = _ANSI_ESCAPE.sub("", text)
    shown = shown.encode("utf-8", "backslashreplace").decode("utf-8")
    left_out = len(shown) - CAUSE_START_CHARS - CAUSE_END_CHARS
    if left_out <= 0:
        return shown
    return (
        f"{shown[:CAUSE_START_CHARS]} [... {left_out} characters left out, the "
        f"whole text is in {where} ...] {shown[-CAUSE_END_CHARS:]}"
    )


# What stands between the traceback of an error and that of the error it led to
_LED_TO = re.compile(
    r"\n\n(?:The above exception was the direct cause of the following exception"
    r"|During handling of the above exception, another exception occurred):\n\n"
    r"(?:Traceback \(most recent call last\):\n)?"
)


def _names_the_error(message: str, trace: str) -> bool:
    """Tell whether a message holds the text of the error a traceback ends with."""
    lines = trace.rstrip().split("\n")
    # The lines of the calls are indented, and the error's first one is not
    first = next((n for n, line in enumerate(lines) if line[:1] != " "), 0)
    error = "\n".join(lines[first:])
    return (re.sub(r"\A[\w.]+(?:: |\Z)", "", error) or error) in message


def _without_repeating_traceback(message: str) -> str:
    """Return a log record's text without a traceback that only repeats it.

    The logging module writes the traceback of the error under the message. When
    the message ends with that error's text, and also holds the text of each
    earlier error that led to it, the traceback adds nothing to the cause. Any
    other traceback stays: an earlier error may be the cause, and so may the last
    line of one in a program's output that the message quotes.

    Args:
        message: The record's text, without its prefix.

    Returns:
        The text, with or without its traceback.
    """
    head, found, trace = message.partition("\nTraceback (most recent call last):\n")
    same = len(os.path.commonprefix([head[::-1], trace[::-1]]))
    before = trace[: len(trace) - same].rsplit("\n", 1)[-1]
    repeats = ": " in trace[len(trace) - same :] and re.fullmatch(r"[\w.]*", before)
    if not (found and repeats):
        return message
    earlier = _LED_TO.split(trace)[:-1]
    return head if all(_names_the_error(head, part) for part in earlier) else message


def _place_in_the_file(folder: Path) -> Tuple[bool, int, str]:
    """Return a sort key that puts test folders in the configuration's order.

    A test's folder begins with the number of its place in the configuration
    file. The replays of one test share it, and their names sort in the order
    they ran. A folder without a number comes after all that have one.

    Args:
        folder: A folder of the experiment.

    Returns:
        Whether the folder has no number, the number, and the folder's name.
    """
    number = re.match(r"[0-9]+(?=_)", folder.name)
    return number is None, int(number[0]) if number else 0, folder.name


class TestStatus(Enum):
    """Test execution status."""

    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"


class ExperimentStatus(Enum):
    """Overall experiment status."""

    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


@dataclass
class TestResult:
    """Individual test result information."""

    name: str
    status: TestStatus
    duration: float
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    error_message: Optional[str] = None
    logs_path: Optional[str] = None
    fast_fail_triggered: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary representation."""
        return {
            "name": self.name,
            "status": self.status.value,
            "duration": self.duration,
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "end_time": self.end_time.isoformat() if self.end_time else None,
            "error_message": self.error_message,
            "logs_path": self.logs_path,
            "fast_fail_triggered": self.fast_fail_triggered,
        }


@dataclass
class FastFailInfo:
    """Fast-fail system information."""

    enabled: bool
    test_level: bool = False
    triggered: bool = False
    reason: Optional[str] = None
    error_category: Optional[str] = None
    termination_time: Optional[datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary representation."""
        return {
            "enabled": self.enabled,
            "test_level": self.test_level,
            "triggered": self.triggered,
            "reason": self.reason,
            "error_category": self.error_category,
            "termination_time": (
                self.termination_time.isoformat() if self.termination_time else None
            ),
        }


@dataclass
class ResourceUsage:
    """Resource usage information."""

    peak_memory_mb: Optional[float] = None
    disk_usage_mb: Optional[float] = None
    docker_images_created: Optional[int] = None
    total_log_size_mb: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary representation."""
        return asdict(self)


@dataclass
class ServiceHealthSummary:
    """Per-service health info for reporting."""

    service_name: str
    service_type: str
    status: str  # "healthy", "degraded", "failed", "unknown"
    exit_code: Optional[int] = None
    crashed: bool = False
    compilation_succeeded: bool = True
    phases_completed: Optional[Dict[str, bool]] = None
    error_summary: Optional[str] = None
    output_completeness: float = 0.0
    # Retained for JSON serialization (included via asdict in to_dict)
    # even though no template currently renders it.
    test_name: Optional[str] = None
    # What stands beside the exit code, such as why it fails nothing
    exit_note: Optional[str] = None

    @property
    def exit_code_text(self) -> str:
        """The exit code with its note, or N/A when no code is known."""
        if self.exit_code is None:
            return "N/A"
        note = f" ({self.exit_note})" if self.exit_note else ""
        return f"{self.exit_code}{note}"

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary representation."""
        return asdict(self)


# What the reports say above the replays' counts, which tell more endings apart
# than the numbers of the test results summary do
REPLAYS_NOTE = (
    "The totals above count an interrupted replay as failed, and the list below "
    "names a replay that never started among the problem tests."
)


@dataclass
class ReplayCounts:
    """How the replays of one test ended; the four counts add up to ``replays``."""

    test: str
    replays: int
    passed: int
    failed: int
    interrupted: int
    not_run: int

    def __str__(self) -> str:
        """Return the counts as text, leaving out those that are zero.

        Returns:
            For example "3 of 10 replays passed, 6 failed, 1 interrupted".
        """
        others = [
            f"{count} {how}"
            for count, how in (
                (self.failed, "failed"),
                (self.interrupted, "interrupted"),
                (self.not_run, "not run"),
            )
            if count
        ]
        return ", ".join([f"{self.passed} of {self.replays} replays passed", *others])

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary representation."""
        return asdict(self)


@dataclass
class ExperimentSummary:
    """Complete experiment summary."""

    experiment_id: str
    status: ExperimentStatus
    start_time: Optional[datetime]
    end_time: Optional[datetime]
    duration: Optional[timedelta]
    configuration_file: Optional[str]
    tests: List[TestResult]
    fast_fail: FastFailInfo
    resources: ResourceUsage
    services: Optional[List[ServiceHealthSummary]] = None
    # Set by the reporter: no log file or record holds them
    teardown_failures: List[Dict[str, Any]] = field(default_factory=list)
    replays: List[ReplayCounts] = field(default_factory=list)

    @property
    def total_tests(self) -> int:
        """Total number of tests."""
        return len(self.tests)

    @property
    def passed_tests(self) -> int:
        """Number of passed tests."""
        return len([t for t in self.tests if t.status == TestStatus.PASSED])

    @property
    def failed_tests(self) -> int:
        """Number of failed tests."""
        return len([t for t in self.tests if t.status == TestStatus.FAILED])

    @property
    def skipped_tests(self) -> int:
        """Number of skipped tests."""
        return len([t for t in self.tests if t.status == TestStatus.SKIPPED])

    @property
    def timeout_tests(self) -> int:
        """Number of timed-out tests."""
        return len([t for t in self.tests if t.status == TestStatus.TIMEOUT])

    @property
    def interrupted_tests(self) -> int:
        """Number of interrupted tests."""
        return len([t for t in self.tests if t.status == TestStatus.INTERRUPTED])

    @property
    def unknown_tests(self) -> int:
        """Number of tests with unknown status."""
        return len([t for t in self.tests if t.status == TestStatus.UNKNOWN])

    @property
    def success_rate(self) -> float:
        """Success rate percentage."""
        if self.total_tests == 0:
            return 0.0
        return (self.passed_tests / self.total_tests) * 100

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary representation."""
        return {
            "experiment_id": self.experiment_id,
            "status": self.status.value,
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "end_time": self.end_time.isoformat() if self.end_time else None,
            "duration_seconds": (
                self.duration.total_seconds() if self.duration else None
            ),
            "configuration_file": self.configuration_file,
            "tests": {
                "total": self.total_tests,
                "passed": self.passed_tests,
                "failed": self.failed_tests,
                "skipped": self.skipped_tests,
                "timeout": self.timeout_tests,
                "interrupted": self.interrupted_tests,
                "unknown": self.unknown_tests,
                "success_rate": self.success_rate,
                "results": [test.to_dict() for test in self.tests],
            },
            "fast_fail": self.fast_fail.to_dict(),
            "resources": self.resources.to_dict(),
            "services": ([s.to_dict() for s in self.services] if self.services else []),
            "teardown_failures": self.teardown_failures,
            # Only an experiment that replays a test has the key
            **(
                {"replays": [counts.to_dict() for counts in self.replays]}
                if self.replays
                else {}
            ),
        }


_TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_CONFIG_FILE = re.compile(r"(?:Loading|Using|Config(?:uration)?)[:\s]+([^\s]+\.ya?ml)")
# What may stand between a key and its value, also over line ends
_SEPARATORS = re.compile(r"[=:\s]+")
# The only letters that an expression which ignores case takes for an ASCII
# one, an i or an s, and that lower() does not turn into it
_FOREIGN_LETTERS = "\u0130\u0131\u017f"


def _with_its_word(word: str, expression: str) -> Tuple[str, "re.Pattern[str]"]:
    """Return an expression that ignores case behind the word it needs."""
    return word.lower(), re.compile(expression, re.IGNORECASE)


# The first of each list that the log holds counts, wherever it stands there
_TERMINATIONS = tuple(
    _with_its_word(text, text)
    for text in (
        "Critical error, terminating experiment",
        "Error cascade detected",
        "Fast-fail terminating",
        "Experiment terminated due to fast-fail",
    )
)
_CATEGORIES = tuple(
    _with_its_word(
        category, rf"(?:error_category|fast.?fail.*category)[=:\s]+{category}\b"
    )
    for category in (
        "DOCKER_BUILD",
        "SERVICE_START",
        "NETWORK_SETUP",
        "TIMEOUT",
        "RESOURCE",
        "CASCADE",
    )
)
_EXPERIMENT_FAILURES = (
    "plugin validation failed",
    "plugin loading failed",
    "docker build failed",
    "service start failed",
    "initialization failed",
    "critical error",
    "experiment failed",
    "finished_early",
)


@dataclass
class _LogFacts:
    """What the summary takes from the lines of an experiment.log read so far."""

    start: Optional[str] = None
    config_file: Optional[str] = None
    names_default_config: bool = False
    last_line: str = ""  # The last one that is not blank
    fast_fail_enabled: bool = False
    test_level: bool = False
    termination: Optional[str] = None
    error_category: Optional[str] = None
    failed: bool = False
    # The last line that held more than separators: a key at its end can have
    # its value on a later line
    before: str = ""
    # Those that would still count more than the one found
    terminations: Tuple[Tuple[str, "re.Pattern[str]"], ...] = _TERMINATIONS
    categories: Tuple[Tuple[str, "re.Pattern[str]"], ...] = _CATEGORIES

    def take(self, line: str) -> None:
        """Add the facts of the next line.

        A look for a fixed word comes before most expressions, which cost far
        more. It is not trusted for a text with one of the foreign letters.

        Args:
            line: The line with its line end.
        """
        if _SEPARATORS.fullmatch(line):
            # It ends no match, so what stands before it, which can be long, is
            # not searched again
            if not line.isspace():
                self.last_line = line
            if "=" in line and not self.before.endswith("=\n"):
                # Between a key and a configuration file no = may stand. One is
                # enough: the look at the end keeps before from growing
                self.before += "=\n"
            return

        text = self.before + line
        lowered = text.lower()
        is_foreign = not text.isascii() and any(
            letter in text for letter in _FOREIGN_LETTERS
        )

        if self.start is None and (match := _TIMESTAMP.search(line)):
            self.start = match[1]
        if self.config_file is None and (".yaml" in line or ".yml" in line):
            if match := _CONFIG_FILE.search(text):
                self.config_file = match[1]
            elif "experiment_config.yaml" in line:
                self.names_default_config = True

        if "fast_fail(enabled=True" in line:
            self.fast_fail_enabled = True
        if "test_level=True" in line or "test_level=true" in line:
            self.test_level = True
        for place, (word, expression) in enumerate(self.terminations):
            if (word in lowered or is_foreign) and (match := expression.search(text)):
                self.termination = match[0]
                self.terminations = self.terminations[:place]
                break
        # "category" has no i and no s, so it needs no look for foreign letters
        if "category" in lowered:
            for place, (word, expression) in enumerate(self.categories):
                if (word in lowered or is_foreign) and expression.search(text):
                    self.error_category = word.upper()
                    self.categories = self.categories[:place]
                    break
        if not self.failed:
            self.failed = any(words in lowered for words in _EXPERIMENT_FAILURES)

        self.last_line = self.before = line


class _ExperimentLog:
    """Reads experiment.log a line at a time, and each line once.

    The summary asks for the log several times, and a run asks for its summary
    twice, while its log still grows: each reading goes on where the last one
    ended.

    The log is taken to grow only at its end. One written anew is noticed only
    if it is another file, or if the last line read no longer stands at its
    place: a change before that line is missed.
    """

    def __init__(self, path: Path) -> None:
        """Start before the first line.

        Args:
            path: The log file.
        """
        self._path = path
        self._state: PathState = None
        self._inode: Optional[int] = None
        self._start_over()

    def _start_over(self) -> None:
        """Forget every line."""
        self._facts = _LogFacts()  # Of the complete lines
        self._offset = 0  # Where the next line begins
        self._last_line = b""

    def read(self) -> _LogFacts:
        """Read what was added since the last reading.

        Returns:
            The facts of the whole file as it is now, if it only grew since
            the last reading. The next reading may change them.

        Raises:
            OSError: If the file cannot be read.
        """
        state = path_state(self._path)
        if state is None or state != self._state:
            self._state = None
            with open(self._path, "rb") as log:
                self._latest = self._read_on(log)
            self._state = state
        return self._latest

    def _read_on(self, log: BinaryIO) -> _LogFacts:
        """Take the lines from where the last reading ended."""
        inode = os.fstat(log.fileno()).st_ino
        log.seek(self._offset - len(self._last_line))
        if inode != self._inode or log.read(len(self._last_line)) != self._last_line:
            # Not a longer file but another one
            self._start_over()
            self._inode = inode
            log.seek(0)
        for line in log:
            # A container's output in the log may hold a byte that is no UTF-8
            text = line.decode("utf-8", errors="replace")
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            if not line.endswith(b"\n"):
                # The file's end so far; the next reading takes the whole line
                facts = replace(self._facts)
                facts.take(text)
                return facts
            self._facts.take(text)
            self._offset += len(line)
            self._last_line = line
        return self._facts


class StatusCollector:
    """Collects and aggregates experiment and test status information.

    A container can write in a test's folder. A file there is read through no link
    below that folder: one that is a link, or lies below one, counts as missing,
    and a WARNING names it. One WARNING stands for all such ``metrics*.json``.
    """

    def __init__(
        self,
        experiment_dir: Path,
        fast_fail_handler: Optional["FastFailHandler"] = None,
    ):
        """Initialize status collector.

        Args:
            experiment_dir: Path to experiment output directory
            fast_fail_handler: The experiment's fast-fail handler. When it is
                given, only the ``terminating_error`` the experiment manager
                recorded on it when stopping the run, on an enabled handler
                or in a run with ``fast_fail.test_level`` on (where a test's
                own handler decides), makes the summary say fast-fail was
                triggered; the fast-fail lines of the log files do not, and
                no test reads triggered. None infers it from the experiment's
                and the tests' log files.
        """
        self.experiment_dir = Path(experiment_dir)
        self.fast_fail_handler = fast_fail_handler
        # Its ``unread`` names what this collector could not read or use
        self.paths = PathGuard()
        # The run as the warnings name it. ascii(): a log handler could
        # not write a name that is not valid UTF-8
        self._run = ascii(str(self.experiment_dir))
        # The places a WARNING has named that are not read
        self._refused_places: Set[str] = set()
        self._log = _ExperimentLog(self.experiment_dir / "experiment.log")
        self.logger = logging.getLogger(__name__)

    def _is_refused(self, error: Exception) -> bool:
        """Say whether a reading met a link, and name it in a WARNING once.

        Args:
            error: What the reading raised.

        Returns:
            True for a link, a named pipe or a device in the file's place, or a link
            on the way to it: the file counts as missing. False for another error.
        """
        if not isinstance(error, RefusedPlaceError):
            return False
        if error.reason not in self._refused_places:
            self._refused_places.add(error.reason)
            self.logger.warning(
                "%s: it is not read, and counts as missing", error.reason
            )
        return True

    def _is_behind_a_link(self, path: Path, test_dir: Path) -> bool:
        """Say whether a link stands in a file's place or on the way to it.

        Asked before whether the file is there: a link that leads to nothing is not
        there for ``os.stat``, which follows it. Such a file is named in a WARNING
        and kept in ``paths.unread``, but for one whose folder is a link to
        nothing: only the WARNING names that.

        Args:
            path: The file.
            test_dir: The test's folder, above which links are followed.

        Returns:
            True for a link, whatever it leads to. False otherwise, also where the
            system refuses the look: the reading says what is wrong then.
        """
        state = path_state(path)
        try:
            names_below(test_dir, path)
        except RefusedPlaceError as e:
            self._is_refused(e)
            self.paths.could_not_read(path, e, state)
            return True
        except OSError:
            pass  # A plain file has no names, and a missing one is no link
        return False

    def _warn_of_refused_metrics(self, refused: List[str]) -> None:
        """Name the first metrics file that is not read, and count the others.

        A container chooses how many of them it leaves.

        Args:
            refused: The place of each and what stands there. Those that a WARNING
                has told of before are left out.
        """
        new = sorted(set(refused) - self._refused_places)
        if new:
            self._refused_places.update(new)
            self.logger.warning(
                "%s: it is not read, and counts as missing%s",
                new[0],
                f" (and {len(new) - 1} more metrics files)" if len(new) > 1 else "",
            )

    def collect_experiment_summary(self) -> ExperimentSummary:
        """Collect complete experiment summary.

        Returns:
            ExperimentSummary: Complete experiment information
        """
        experiment_id = self.experiment_dir.name

        # Extract experiment-level information
        experiment_info = self._extract_experiment_info()
        fast_fail_info = self._extract_fast_fail_info()
        resource_usage = self._extract_resource_usage()

        test_results = self._collect_test_results()

        # Extract service health from analysis artifacts
        service_health = self._extract_service_health()

        self._apply_recorded_termination(fast_fail_info)

        # Aggregate test-level fast_fail into experiment-level, unless the
        # run's handler says whether fast-fail stopped it
        if self.fast_fail_handler is None and not fast_fail_info.triggered:
            for test in test_results:
                if test.fast_fail_triggered:
                    fast_fail_info.triggered = True
                    fast_fail_info.reason = (
                        fast_fail_info.reason
                        or f"Fast-fail triggered by test: {test.name}"
                    )
                    break

        # Determine overall experiment status
        experiment_status = self._determine_experiment_status(
            test_results, fast_fail_info
        )

        return ExperimentSummary(
            experiment_id=experiment_id,
            status=experiment_status,
            start_time=experiment_info.get("start_time"),
            end_time=experiment_info.get("end_time"),
            duration=experiment_info.get("duration"),
            configuration_file=experiment_info.get("config_file"),
            tests=test_results,
            fast_fail=fast_fail_info,
            resources=resource_usage,
            services=service_health if service_health else None,
        )

    def _apply_recorded_termination(self, fast_fail_info: FastFailInfo) -> None:
        """Mark fast-fail triggered by the error the manager stopped the run on.

        Only an enabled handler on which the experiment manager recorded its
        terminating error counts: a critical error the run went on after does
        not. With ``fast_fail.test_level`` on, the failing test's own handler
        decided, so the error recorded on the experiment's handler counts
        whether or not that handler is enabled. The reason names the error's
        own severity and category.
        """
        handler = self.fast_fail_handler
        if handler is None or not (handler.enabled or fast_fail_info.test_level):
            return
        error = getattr(handler, "terminating_error", None)
        if error is None:
            return
        category = error.category.value
        severity = error.severity.name.title()
        fast_fail_info.triggered = True
        # The run's log holds the error's whole text too
        fast_fail_info.reason = _shown_cause(
            f"{severity} {category} error: {error}", "experiment.log"
        )
        fast_fail_info.error_category = category
        fast_fail_info.termination_time = error.timestamp

    def _extract_experiment_info(self) -> Dict[str, Any]:
        """Extract experiment-level information from logs."""
        info = {}

        # Parse experiment.log for timing and configuration info
        experiment_log = self.experiment_dir / "experiment.log"
        if self.paths.look_at(experiment_log):
            try:
                with self.paths.reading(experiment_log):
                    log = self._log.read()

                # Extract start time (first log entry)
                if log.start:
                    info["start_time"] = datetime.strptime(
                        log.start, "%Y-%m-%d %H:%M:%S"
                    )

                # Extract configuration file
                if log.config_file:
                    info["config_file"] = log.config_file
                elif log.names_default_config:
                    info["config_file"] = "experiment_config.yaml"

                # Extract end time (last log entry). A line can hold line ends
                # of another kind, which count too
                last_line = log.last_line.strip().split("\n")[-1]
                end_match = _TIMESTAMP.search(last_line)
                if end_match:
                    info["end_time"] = datetime.strptime(
                        end_match.group(1), "%Y-%m-%d %H:%M:%S"
                    )

                # Calculate duration
                if "start_time" in info and "end_time" in info:
                    info["duration"] = info["end_time"] - info["start_time"]
                elif "start_time" in info:
                    # Fallback: use file modification time as approximate end
                    try:
                        mtime = datetime.fromtimestamp(experiment_log.stat().st_mtime)
                        info["end_time"] = mtime
                        info["duration"] = mtime - info["start_time"]
                    except OSError:
                        pass

            except Exception as e:
                self.logger.warning(
                    "Failed to parse experiment.log of %s: %s", self._run, e
                )

        # Fallback: check if config file exists in experiment directory
        if "config_file" not in info:
            for name in [
                "experiment_config.yaml",
                "experiment_config.yml",
                "config.yaml",
            ]:
                config_path = self.experiment_dir / name
                if self.paths.look_at(config_path):
                    info["config_file"] = str(config_path)
                    break

        return info

    def _extract_fast_fail_info(self) -> FastFailInfo:
        """Extract fast-fail system information.

        Whether fast-fail is enabled comes from experiment.log and
        experiment_config.yaml. Whether it stopped the run is inferred from
        experiment.log's termination lines only when no fast-fail handler was
        given: with one, the handler's recorded termination decides.
        """
        fast_fail_info = FastFailInfo(enabled=False)

        # Check experiment.log for fast-fail configuration
        experiment_log = self.experiment_dir / "experiment.log"
        if self.paths.look_at(experiment_log):
            try:
                with self.paths.reading(experiment_log):
                    log = self._log.read()

                # Look for fast-fail configuration
                fast_fail_info.enabled = log.fast_fail_enabled

                # Check for test_level control
                fast_fail_info.test_level = log.test_level

                # Look for fast-fail termination. The handler logs a cascade
                # also when fast-fail is off and the run goes on, so the run's
                # handler, when given, decides instead
                if self.fast_fail_handler is None and log.termination:
                    fast_fail_info.triggered = True
                    fast_fail_info.reason = log.termination

                # Look for error categories
                fast_fail_info.error_category = log.error_category

            except Exception as e:
                self.logger.warning(
                    "Failed to extract fast-fail info of %s: %s", self._run, e
                )

        # Fallback: check experiment_config.yaml (more reliable than log parsing)
        config_file = self.experiment_dir / "experiment_config.yaml"
        if self.paths.look_at(config_file):
            try:
                import yaml

                with (
                    self.paths.reading(config_file),
                    open(config_file, "r", encoding="utf-8") as f,
                ):
                    try:
                        config = yaml.safe_load(f)
                    except yaml.YAMLError as e:
                        raise ValueError(str(e)) from e
                    if config and not isinstance(config, dict):
                        raise ValueError("it holds no mapping")
                ff_config = config.get("fast_fail", {}) if config else {}
                if isinstance(ff_config, dict):
                    if ff_config.get("enabled"):
                        fast_fail_info.enabled = True
                    if ff_config.get("test_level"):
                        fast_fail_info.test_level = True
            except Exception as e:
                self.logger.warning(
                    "Failed to parse config YAML of %s for fast-fail: %s",
                    self._run,
                    e,
                )

        return fast_fail_info

    def _extract_resource_usage(self) -> ResourceUsage:
        """Extract resource usage information."""
        resources = ResourceUsage()
        refused_metrics: List[str] = []

        try:
            # Calculate total log size
            total_size = 0
            for log_file in self.experiment_dir.rglob("*.log"):
                try:
                    total_size += log_file.stat().st_size
                except (OSError, FileNotFoundError):
                    continue

            resources.total_log_size_mb = total_size / (1024 * 1024)

            # Check for metrics files
            metrics_files = list(self.experiment_dir.rglob("metrics*.json"))
            if metrics_files:
                for metrics_file in metrics_files:
                    try:
                        with open(
                            metrics_file,
                            "r",
                            encoding="utf-8",
                            opener=opener_below(self.experiment_dir),
                        ) as f:
                            metrics_data = json.load(f)

                        # Extract memory usage if available
                        # Try multiple formats: direct, resource_metrics, summary
                        memory_mb = None
                        if "memory" in metrics_data:
                            memory_mb = metrics_data["memory"].get("peak_mb")
                        if not memory_mb and "resource_metrics" in metrics_data:
                            rm = metrics_data["resource_metrics"]
                            if isinstance(rm, dict):
                                mem_usage = rm.get("memory_usage", {})
                                memory_mb = mem_usage.get("peak")
                        if memory_mb and (
                            not resources.peak_memory_mb
                            or memory_mb > resources.peak_memory_mb
                        ):
                            resources.peak_memory_mb = memory_mb

                        # Extract disk usage if available
                        disk_mb = None
                        if "disk" in metrics_data:
                            disk_mb = metrics_data["disk"].get("used_mb")
                        if not disk_mb and "resource_metrics" in metrics_data:
                            rm = metrics_data["resource_metrics"]
                            if isinstance(rm, dict):
                                disk_mb = rm.get("disk_usage_mb")
                        if disk_mb and (
                            not resources.disk_usage_mb
                            or disk_mb > resources.disk_usage_mb
                        ):
                            resources.disk_usage_mb = disk_mb

                    except RefusedPlaceError as e:
                        refused_metrics.append(e.reason)
                    except (json.JSONDecodeError, OSError) as e:
                        self.logger.debug(
                            f"Failed to parse metrics file {metrics_file}: {e}"
                        )

            # Count the images built: each build writes one log, named after
            # its image, in a docker_builds folder of a test's directory or of
            # the experiment's
            build_logs = {
                log.name for log in self.experiment_dir.rglob("docker_builds/*.log")
            }
            if build_logs:
                resources.docker_images_created = len(build_logs)

        except Exception as e:
            self.logger.warning(
                "Failed to extract resource usage of %s: %s", self._run, e
            )
        finally:
            self._warn_of_refused_metrics(refused_metrics)

        return resources

    def _collect_test_results(self) -> List[TestResult]:
        """Collect the results of all tests, in the configuration file's order."""
        test_results = []

        # Find all test directories (typically named after tests)
        try:
            with self.paths.reading(self.experiment_dir):
                test_dirs = [
                    d
                    for d in self.experiment_dir.iterdir()
                    if self.paths.is_folder(d)
                    and d.name not in ["logs", "metrics", "outputs"]
                ]
        except OSError as e:
            self.logger.warning("Error scanning experiment dir %s: %s", self._run, e)
            test_dirs = []

        for test_dir in sorted(test_dirs, key=_place_in_the_file):
            test_result = self._extract_test_result(test_dir)
            if test_result:
                test_results.append(test_result)

        return test_results

    def _extract_test_result(self, test_dir: Path) -> Optional[TestResult]:
        """Extract result information for a single test.

        The newest outcome record of the storage observer (see
        :meth:`_read_test_outcome`) decides the status. It decides over the
        analysis file and over every keyword of ``test.log``, the timeout and
        interruption keywords included: the experiment manager records an
        interrupted test as ``test.failed``, so such a test reads FAILED.
        Without a record, the analysis file and then the keywords decide
        (:meth:`_determine_test_status`). A ``test.log`` that is missing or
        cannot be read leaves the recorded status, or UNKNOWN, and the
        recorded error.

        Args:
            test_dir: The test's output directory.

        Returns:
            The test's result.
        """
        test_name = test_dir.name
        test_log = test_dir / "test.log"
        recorded_status, recorded_error = self._read_test_outcome(test_dir)

        if self._is_behind_a_link(test_log, test_dir) or not self.paths.look_at(
            test_log
        ):
            return TestResult(
                name=test_name,
                status=recorded_status or TestStatus.UNKNOWN,
                duration=0.0,
                error_message=recorded_error,
                logs_path=str(test_dir.relative_to(self.experiment_dir)),
            )

        try:
            with (
                self.paths.reading(test_log),
                open(
                    test_log,
                    "r",
                    encoding="utf-8",
                    errors="replace",
                    opener=opener_below(test_dir),
                ) as f,
            ):
                content = f.read()
                # Extract timing information; raises for a date that
                # does not exist
                start_time, end_time, duration = self._extract_test_timing(content)

            status = recorded_status or self._determine_test_status(content, test_dir)

            # Extract error message if failed: the log's first error record,
            # else the failure record's message
            error_message = None
            if status in [
                TestStatus.FAILED,
                TestStatus.TIMEOUT,
                TestStatus.INTERRUPTED,
            ]:
                cause = self._extract_error_message(content)
                error_message = (
                    _shown_cause(cause, f"{test_name}/test.log")
                    if cause
                    else recorded_error
                )

            # Check if fast-fail was triggered for this test. Given the run's
            # handler, its recorded termination alone says so, for the test as
            # for the experiment
            fast_fail_patterns = [
                "fast-fail triggered",
                "fast_fail(triggered=true",
                "terminating experiment due to",
                "fast-fail terminating",
            ]
            fast_fail_triggered = self.fast_fail_handler is None and any(
                pattern in content.lower() for pattern in fast_fail_patterns
            )

            return TestResult(
                name=test_name,
                status=status,
                duration=duration,
                start_time=start_time,
                end_time=end_time,
                error_message=error_message,
                logs_path=str(test_dir.relative_to(self.experiment_dir)),
                fast_fail_triggered=fast_fail_triggered,
            )

        except Exception as e:
            if not self._is_refused(e):
                self.logger.warning(
                    "Failed to extract test result for %s of %s: %s",
                    ascii(test_name),
                    self._run,
                    e,
                )
            return TestResult(
                name=test_name,
                status=recorded_status or TestStatus.UNKNOWN,
                duration=0.0,
                error_message=recorded_error,
                logs_path=str(test_dir.relative_to(self.experiment_dir)),
            )

    # The storage observer's files in a test directory that carry the test's
    # outcome: it writes a test.failed record to the first at once, and a
    # test.completed record to the second when the test's observers are
    # flushed at teardown
    _OUTCOME_FILES = ("error_events.jsonl", "test_results.jsonl")
    _OUTCOME_STATUSES = {
        "test.failed": TestStatus.FAILED,
        "test.completed": TestStatus.PASSED,
    }

    def _read_test_outcome(
        self, test_dir: Path
    ) -> Tuple[Optional[TestStatus], Optional[str]]:
        """Read a test's outcome from the storage observer's records.

        The newest ``test.failed`` or ``test.completed`` record of the test
        directory's ``error_events.jsonl`` and ``test_results.jsonl`` decides,
        by its ISO timestamp; on a tie the failure wins. A line that is not a
        JSON object, or that has no such ``event_type`` (as an ``error_type``
        record has none), is skipped, and so is a file that cannot be read.
        That file, and one with a line that is not a JSON object, is named in
        ``paths.unread``.

        Args:
            test_dir: The test's output directory.

        Returns:
            FAILED and the record's error message as the reports show it (see
            ``_shown_cause``), PASSED and None, or ``(None, None)`` when the
            directory holds no such record.
        """
        newest: Optional[Dict[str, Any]] = None
        newest_timestamp = newest_name = ""
        for name in self._OUTCOME_FILES:
            outcome_file = test_dir / name
            state = path_state(outcome_file)
            try:
                with open(
                    outcome_file,
                    encoding="utf-8",
                    errors="replace",
                    opener=opener_below(test_dir),
                ) as f:
                    text = f.read()
            except OSError as e:
                self._is_refused(e)
                self.paths.could_not_read(outcome_file, e, state)
                continue
            is_damaged = False
            for line in text.split("\n"):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict):
                        raise ValueError("it is no object")
                    event_type = record.get("event_type")
                    timestamp = str(record.get("timestamp", ""))
                except (ValueError, RecursionError):
                    # JSONDecodeError, an integer too long to parse, or no
                    # object; RecursionError for a line nested too deeply
                    is_damaged = True
                    continue
                # A tuple: an event type that is a list has no hash
                if event_type not in tuple(self._OUTCOME_STATUSES):
                    continue
                if newest is None or timestamp > newest_timestamp:
                    newest, newest_timestamp = record, timestamp
                    newest_name = name
            if is_damaged:
                self.paths.could_not_read(outcome_file, state=state)
        if newest is None:
            return None, None
        status = self._OUTCOME_STATUSES[newest["event_type"]]
        if status is not TestStatus.FAILED:
            return status, None
        cause = newest.get("error_message") or None
        if isinstance(cause, str):
            cause = _shown_cause(cause, f"{test_dir.name}/{newest_name}")
        return status, cause

    # Patterns indicating actual test execution start (not initialization)
    _EXECUTION_START_PATTERNS = [
        re.compile(r"Starting Test:", re.IGNORECASE),
        re.compile(r"Test execution started", re.IGNORECASE),
        re.compile(r"Deploying environment", re.IGNORECASE),
        re.compile(r"Environment setup started", re.IGNORECASE),
    ]

    def _extract_test_timing(
        self, content: str
    ) -> Tuple[Optional[datetime], Optional[datetime], float]:
        """Extract timing information from test log content.

        The start is the timestamp of the first line that marks the test's
        execution start, else of the first line. The end is the timestamp of
        the last line that carries one: a record can span several lines (a
        message with line breaks, or a traceback), and its later lines carry
        none.
        """
        lines = content.strip().split("\n")
        start_time = None
        end_time = None
        duration = 0.0

        # Look for actual execution start marker first
        for line in lines:
            if any(p.search(line) for p in self._EXECUTION_START_PATTERNS):
                start_match = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
                if start_match:
                    start_time = datetime.strptime(
                        start_match.group(1), "%Y-%m-%d %H:%M:%S"
                    )
                    break

        # Fallback: use first log entry timestamp
        if start_time is None and lines:
            start_match = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", lines[0])
            if start_match:
                start_time = datetime.strptime(
                    start_match.group(1), "%Y-%m-%d %H:%M:%S"
                )

        # Extract end time (the last line that carries a timestamp)
        for line in reversed(lines):
            end_match = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
            if end_match:
                end_time = datetime.strptime(end_match.group(1), "%Y-%m-%d %H:%M:%S")
                break

        # Calculate duration
        if start_time and end_time:
            duration = (end_time - start_time).total_seconds()

        return start_time, end_time, duration

    def _read_json(self, path: Path, kind: type, test_dir: Path) -> Any:
        """Read one analysis file, UTF-8 with or without a byte-order mark.

        A file that cannot be used is kept in ``paths.unread``.

        Args:
            path: The file.
            kind: The type its whole content must have.
            test_dir: The test's folder, below which no link is followed.

        Returns:
            The parsed content, of that type.

        Raises:
            OSError: If the file cannot be read; RefusedPlaceError for a link.
            ValueError: If it is not UTF-8, is not JSON, holds an integer too
                long to parse or holds another type.
            RecursionError: If it is nested too deeply to parse.
        """
        opener = opener_below(test_dir)
        with (
            self.paths.reading(path),
            open(path, encoding="utf-8-sig", opener=opener) as f,
        ):
            content = json.load(f)
            if not isinstance(content, kind):
                raise ValueError(f"it holds no {kind.__name__}")
        return content

    def _determine_test_status(self, content: str, test_dir: Path) -> TestStatus:
        """Determine a test's status from its analysis, its log and its folders.

        What cannot be read is kept in ``paths.unread``. An analysis file that
        is missing, may not be opened or is cut short leaves the decision to
        the log. For one that may not be looked at, and for such a logs
        folder, the Python version decides: this raises, or they count as
        missing. An analysis file behind a link counts as missing in every
        version.

        Raises:
            OSError: The analysis file or the logs folder may not be looked at.
            ValueError: The analysis file is JSON of another shape, or a
                tester's results are null or no object and no tester before it
                failed. The caller gives the test's result up as UNKNOWN.
            RecursionError: The analysis file is nested too deeply.
        """
        # 1. Check analysis_results.json first (authoritative source)
        analysis_file = test_dir / "analysis" / "analysis_results.json"
        is_link = self._is_behind_a_link(analysis_file, test_dir)
        self.paths.look_at(analysis_file)
        # Not look_at's answer, which would move the verdict in some versions
        if not is_link and analysis_file.exists():
            state = path_state(analysis_file)
            try:
                analysis = self._read_json(analysis_file, dict, test_dir)
                # null is no damage: it is written for a tester that gave no
                # result, or whose analysis raised
                if not all(
                    isinstance(tester_data, dict)
                    and isinstance(tester_data.get("results", {}), (dict, type(None)))
                    for tester_data in analysis.values()
                ):
                    self.paths.could_not_read(analysis_file, state=state)
                has_any_result = False
                for _tester_name, tester_data in analysis.items():
                    results = tester_data if isinstance(tester_data, dict) else {}
                    # Check nested "results" key or top-level
                    result_data = results.get("results", results)
                    if not isinstance(result_data, dict):
                        raise ValueError("a tester has no results in its analysis")
                    if result_data.get("passed") is False:
                        return TestStatus.FAILED
                    elif result_data.get("passed") is True:
                        has_any_result = True
                # Only return PASSED if all testers passed (none returned False)
                if has_any_result:
                    return TestStatus.PASSED
            except (json.JSONDecodeError, OSError) as e:
                if not self._is_refused(e):
                    self.logger.warning(
                        "analysis_results.json at %s failed to parse: %s. "
                        "Falling back to keyword-based status detection.",
                        analysis_file,
                        e,
                    )

        # 2. Fall back to keyword matching with specific patterns
        #    (Match log-level prefixed patterns, not bare words)
        content_lower = content.lower()

        failure_indicators = [
            "- error -",
            "- critical -",
            "explicitly failed:",
            "docker build failed",
            "service start failed",
            "port conflict",
        ]

        timeout_indicators = [
            "timed out",
            "timeout exceeded",
            "timeout: failed to run",
        ]

        if any(indicator in content_lower for indicator in timeout_indicators):
            return TestStatus.TIMEOUT

        if any(indicator in content_lower for indicator in failure_indicators):
            return TestStatus.FAILED

        # Check for success indicators
        success_indicators = [
            "test completed successfully",
            "execution completed successfully",
            "all tests passed",
        ]

        if any(indicator in content_lower for indicator in success_indicators):
            return TestStatus.PASSED

        # Check for interruption indicators
        interruption_indicators = [
            "experiment interrupted",
            "terminated by signal",
            "killed by signal",
            "aborted by user",
        ]

        if any(indicator in content_lower for indicator in interruption_indicators):
            return TestStatus.INTERRUPTED

        # 3. Check directory structure for additional clues
        logs_dir = test_dir / "logs"
        self._keep_unread_logs(logs_dir)
        if logs_dir.exists():  # Can raise, as for the analysis file
            try:
                has_any_content = any(logs_dir.rglob("*"))
            except OSError:
                has_any_content = False
            # Truly empty logs dir (no files at all) suggests early failure; one
            # that may not be listed looks the same here
            if not has_any_content:
                return TestStatus.FAILED

            # Check for error files
            try:
                error_files = list(logs_dir.rglob("*.err.log"))
            except OSError:
                error_files = []
            if error_files:
                for error_file in error_files:
                    try:
                        if error_file.stat().st_size > 0:  # Non-empty error file
                            return TestStatus.FAILED
                    except OSError:
                        continue

        # If we can't determine status clearly, assume unknown
        return TestStatus.UNKNOWN

    def _keep_unread_logs(self, logs_dir: Path) -> None:
        """Keep in ``paths.unread`` what hides a test's error files.

        These are the folders that cannot be listed, and the links and the
        ``*.err.log`` that may not be looked at. ``rglob`` passes over them
        without a word, or ends at such a link.

        Args:
            logs_dir: The test's logs folder.
        """
        states = {str(logs_dir): path_state(logs_dir)}

        def keep(error: OSError) -> None:
            path = error.filename
            self.paths.could_not_read(path, error, states.get(path))

        for folder, subfolders, names in os.walk(logs_dir, onerror=keep):
            for name in subfolders:
                # Before the folder is read, as for a file
                path = os.path.join(folder, name)
                states[path] = path_state(path)
            for name in subfolders + names:
                path = os.path.join(folder, name)
                if name.endswith(".err.log") or os.path.islink(path):
                    self.paths.look_at(path)

    def _extract_error_message(self, content: str) -> Optional[str]:
        """Return the text of the first record of a log that holds an error word.

        The date and the level that begin the record are left out, and nothing
        else in square brackets. A record can span several lines, up to the next
        line that begins as its first one does. A line with neither date nor
        level, as another log format may write it, is read alone.

        Args:
            content: The text of the log.

        Returns:
            The record's whole text, or None when no line holds an error word.
        """
        lines = _ANSI_ESCAPE.sub("", content).split("\n")

        # Look for lines containing error keywords
        error_keywords = ["ERROR", "CRITICAL", "Exception", "Failed", "failed"]

        for number, line in enumerate(lines):
            if any(keyword in line for keyword in error_keywords):
                prefix = _LOG_PREFIX.match(line)
                begins = [name for name, found in prefix.groupdict().items() if found]
                record = [line[prefix.end() :]]
                for at in range(number + 1, len(lines) if begins else 0):
                    if all(map(_LOG_PREFIX.match(lines[at]).group, begins)):
                        break
                    record.append(lines[at])
                message = _without_repeating_traceback("\n".join(record).strip())
                if message:
                    return message

        return None

    def _extract_service_health(self) -> List[ServiceHealthSummary]:
        """Extract service health from analysis/service_health.json files.

        A file that cannot be read or parsed, or that holds no list, is left
        out, and so is an entry that ``_health_summary`` refuses, with one
        warning per file.

        Returns:
            The services' health, test by test in the configuration file's order.
        """
        summaries: List[ServiceHealthSummary] = []

        # Find all test directories
        try:
            test_dirs = [
                d
                for d in self.experiment_dir.iterdir()
                if self.paths.is_folder(d)
                and d.name not in ("logs", "metrics", "outputs")
            ]
        except OSError as e:
            self.logger.warning(
                "Error scanning %s for service health: %s", self._run, e
            )
            test_dirs = []

        for test_dir in sorted(test_dirs, key=_place_in_the_file):
            health_file = test_dir / "analysis" / "service_health.json"
            if self._is_behind_a_link(health_file, test_dir):
                continue
            if not self.paths.look_at(health_file):
                continue
            state = path_state(health_file)
            try:
                entries = self._read_json(health_file, list, test_dir)
                refusals = []
                for entry in entries:
                    try:
                        summaries.append(self._health_summary(entry, test_dir.name))
                    except (ValueError, RecursionError) as e:
                        refusals.append(str(e))
                if refusals:
                    self.paths.could_not_read(health_file, state=state)
                    self.logger.warning(
                        "Leaving out %d of %d entries of %s; the first: %s",
                        len(refusals),
                        len(entries),
                        ascii(str(health_file)),
                        refusals[0],
                    )
            except (OSError, ValueError, RecursionError) as e:
                if not self._is_refused(e):
                    self.logger.warning(
                        "Failed to parse service health from %s: %s", health_file, e
                    )

        return summaries

    def _health_summary(self, entry: Any, test_name: str) -> ServiceHealthSummary:
        """Make one entry of a health file a summary that can be made a dict.

        Args:
            entry: The entry, as parsed.
            test_name: The name of the test the file belongs to.

        Returns:
            The service's summary.

        Raises:
            ValueError: If the entry is not an object.
            RecursionError: If it holds a value nested too deeply to be copied.
        """
        if not isinstance(entry, dict):
            raise ValueError("it is no object")
        summary = ServiceHealthSummary(
            service_name=entry.get("service_name", "unknown"),
            service_type=entry.get("service_type", "unknown"),
            status=entry.get("status", "unknown"),
            exit_code=entry.get("exit_code"),
            crashed=entry.get("crashed", False),
            compilation_succeeded=entry.get("compilation_succeeded", True),
            phases_completed=entry.get("phases_completed"),
            error_summary=entry.get("error_summary"),
            output_completeness=entry.get("output_completeness", 0.0),
            test_name=test_name,
            exit_note=entry.get("exit_note"),
        )
        # Raises here for this entry, not later for the whole experiment
        summary.to_dict()
        return summary

    def _determine_experiment_status(
        self, test_results: List[TestResult], fast_fail_info: FastFailInfo
    ) -> ExperimentStatus:
        """Determine overall experiment status."""
        if fast_fail_info.triggered:
            return ExperimentStatus.FAILED

        if not test_results:
            # Check experiment log for plugin failure or early termination
            experiment_log = self.experiment_dir / "experiment.log"
            if self.paths.look_at(experiment_log):
                try:
                    with self.paths.reading(experiment_log):
                        log = self._log.read()
                    if log.failed:
                        return ExperimentStatus.FAILED
                except OSError:
                    pass
            return ExperimentStatus.UNKNOWN

        failed_tests = [t for t in test_results if t.status == TestStatus.FAILED]
        timeout_tests = [t for t in test_results if t.status == TestStatus.TIMEOUT]
        interrupted_tests = [
            t for t in test_results if t.status == TestStatus.INTERRUPTED
        ]

        if interrupted_tests:
            return ExperimentStatus.INTERRUPTED

        if timeout_tests:
            return ExperimentStatus.TIMEOUT

        if failed_tests:
            return ExperimentStatus.FAILED

        # Check if all tests passed
        passed_tests = [t for t in test_results if t.status == TestStatus.PASSED]
        if passed_tests and len(passed_tests) == len(test_results):
            return ExperimentStatus.COMPLETED

        return ExperimentStatus.UNKNOWN
