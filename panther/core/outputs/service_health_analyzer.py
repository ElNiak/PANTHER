"""Generic service health analysis for all PANTHER services.

Analyzes outputs from IUT and tester services to determine execution health
without requiring per-service implementation. Works with the standard phase
directory structure (pre-compile/, compile/, runtime/, test/), and with the
log that the start script of Docker Compose or of Localhost keeps of what it ran.
"""

import glob
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Collection,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
)

from panther.plugins.environments.network_environment.link_safe_copy import (
    RefusedPlaceError,
    names_below,
    opener_below,
)

if TYPE_CHECKING:
    from panther.plugins.services.services_interface import IServiceManager

logger = logging.getLogger(__name__)

STANDARD_PHASES = ["pre-compile", "compile", "runtime", "test"]

# Generic error patterns (not protocol-specific)
ERROR_PATTERNS = [
    re.compile(r"Segmentation fault", re.IGNORECASE),
    re.compile(r"SIGSEGV"),
    re.compile(r"SIGABRT"),
    re.compile(r"core dumped", re.IGNORECASE),
    re.compile(r"No such file or directory"),
    re.compile(r"timed?\s*out|timeout exceeded|timeout:\s*failed", re.IGNORECASE),
    re.compile(r"^ERROR:", re.MULTILINE),
    re.compile(r"^FATAL:", re.MULTILINE),
    re.compile(r"Failed:", re.IGNORECASE),
    re.compile(r"Connection refused"),
    re.compile(r"Permission denied"),
    re.compile(r"killed", re.IGNORECASE),
    re.compile(r"OOM|Out of memory", re.IGNORECASE),
]

EXIT_CODE_PATTERNS = [
    re.compile(r"exit(?:\s+|_)code[:\s]+(\d+)", re.IGNORECASE),
    re.compile(r"return(?:\s+|_)code[:\s]+(\d+)", re.IGNORECASE),
    re.compile(r"exited\s+with\s+(?:code\s+)?(\d+)", re.IGNORECASE),
    re.compile(r"status[:\s]+(\d+)", re.IGNORECASE),
]

# How many characters of the errors the reports show for a service
ERROR_SUMMARY_CHARS = 200

# A line a start script logs, and the messages of the Docker Compose entrypoint
# that tell what became of the service's run command
_ENTRYPOINT_LINE = re.compile(r"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] (.*)")
_ATTEMPT_START = "Current working directory: "
_RUN_COMMAND_STARTS = "Running command: "
_POST_RUN_STARTS = "Executing post-run commands..."
_ERROR = "ERROR: "
_FAILURES = (_ERROR, "Failed to change to directory: ")
_NOT_EXECUTED = ("ERROR: Command not found", "ERROR: Command invoked cannot execute")
_COMMAND_EXIT = re.compile(r"Command \S+ in phase \S+ exited with status -?\d+")

# What the entrypoint logs right after a run command that ended with another
# status than 0. The lines that name no number stand for the code beside them.
_COMMAND_ENDED = ("ERROR: Command ", "WARNING: Command ")
_ENDED_WITH = re.compile(
    r"(?:ERROR: Command failed with (?:unknown )?exit status"
    r"|WARNING: Command ended with status) (\d{1,9})(?: .*)?",
    re.ASCII,
)
_ENDED_AS = {
    "ERROR: Command invoked cannot execute": 126,
    "ERROR: Command not found": 127,
    "ERROR: Command terminated by Ctrl+C (SIGINT)": 130,
    "ERROR: Command terminated by signal (segmentation fault)": 139,
    "ERROR: Command terminated by SIGTERM": 143,
}
# The line for a program that its time limit ended. The closing line names 137
# instead of the time limit's code when the program had to be killed.
_TIMED_OUT = "WARNING: Command timed out after "
_CODE = re.compile(r"-?\d{1,9}", re.ASCII)

# What the entrypoint logs when it hands PANTHER's request to stop on to a program
# that still runs: from there on, the program's end is PANTHER's doing. Its other
# lines on such a request leave the program's end its own.
_STOP_PASSED_ON = "PANTHER's stop request: passed on to the command"

# The log all services of a Localhost test share, beside their folders
_SHARED_LOG = "combined.log"
_CRITICAL_STEP = re.compile(r"critical (\S+ step \d+) failed: ")

# The code of a command that its time limit ended, which is a normal end
_TIME_LIMIT_CODE = 124
# The code of a tester that stopped at a violation, among other errors
_VIOLATION_CODE = 1
_VIOLATION_NOTE = "violation reported"

# The signals of Linux that end a program; a shell gives 128 more as its code
_SIGNALS = {
    1: "SIGHUP",
    2: "SIGINT",
    3: "SIGQUIT",
    4: "SIGILL",
    5: "SIGTRAP",
    6: "SIGABRT",
    7: "SIGBUS",
    8: "SIGFPE",
    9: "SIGKILL",
    11: "SIGSEGV",
    13: "SIGPIPE",
    15: "SIGTERM",
}
# The codes of the signals that a program's own fault raises
_CRASH_CODES = (132, 133, 134, 135, 136, 139)


def _integer(value: Any) -> Optional[int]:
    """Return a value that is an integer and not a boolean, else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _code_between(message: str, before: str, after: str = "") -> Optional[int]:
    """Return the exit code that is all a message holds between two texts.

    A shell keeps the low eight bits of a status, and so does this.
    """
    if not (message.startswith(before) and message.endswith(after)):
        return None
    code = message[len(before) : len(message) - len(after)]
    return int(code) & 255 if _CODE.fullmatch(code) else None


class _ProgramEnd(NamedTuple):
    """What a start script's log says of the last run of a service's program.

    ``ended`` is set for a program that has ended, whatever its code, ``running``
    for one that was started and not seen to end, and ``stopped`` when PANTHER then
    had it stopped. ``step_note`` says that the container, or a command run after
    the program, ended with another code.
    """

    code: Optional[int] = None
    ended: bool = False
    running: bool = False
    stopped: bool = False
    step_note: Optional[str] = None


@dataclass
class ServiceHealth:
    """Health assessment for a single service.

    ``not_run_reason`` says why the service's program did not run, and is None
    for one that ran or whose entrypoint kept no log. ``restart_count`` is how
    many times Docker restarted its container, or None when that was not read.
    ``violation_reported`` is set for a tester whose analysis reported a violation,
    ``time_limit_reached`` when a record, not the program's words, says 124.
    ``exit_note`` is what the reports show beside the exit code: why an error's
    code does not fail the service, or why the container has another code.
    """

    service_name: str
    service_type: str  # "iut" or "tester"
    phases_completed: Dict[str, bool] = field(default_factory=dict)
    exit_code: Optional[int] = None
    crashed: bool = False
    error_summary: Optional[str] = None
    stderr_errors: List[str] = field(default_factory=list)
    compilation_succeeded: bool = True
    has_output_artifacts: bool = False
    log_size_bytes: int = 0
    output_files_found: int = 0
    output_files_expected: int = 0
    not_run_reason: Optional[str] = None
    restart_count: Optional[int] = None
    violation_reported: bool = False
    time_limit_reached: bool = False
    exit_note: Optional[str] = None

    @property
    def ended_at_a_violation(self) -> bool:
        """Whether the exit code is the one of a tester that reported a violation."""
        return self.violation_reported and self.exit_code == _VIOLATION_CODE

    @property
    def ended_with_an_error(self) -> bool:
        """Whether the exit code is an error's: not a time limit's or a violation's."""
        if self.ended_at_a_violation or self.time_limit_reached:
            return False
        return self.exit_code not in (None, 0)

    @property
    def status(self) -> str:
        """Derive overall status from health indicators.

        A service whose program did not run, or ended with an error, is failed.
        One Docker restarted is degraded when nothing else makes it failed.
        """
        if self.not_run_reason:
            return "failed"
        if self.crashed or self.ended_with_an_error:
            return "failed"
        if not self.compilation_succeeded:
            return "failed"
        if self.stderr_errors or (self.restart_count or 0) > 0:
            return "degraded"
        if not any(self.phases_completed.values()):
            return "unknown"
        return "healthy"

    @property
    def output_completeness(self) -> float:
        """Ratio of found vs expected output files (0.0 - 1.0)."""
        if self.output_files_expected == 0:
            return 1.0 if self.output_files_found > 0 else 0.0
        return min(self.output_files_found / self.output_files_expected, 1.0)

    def to_dict(self) -> Dict:
        """Convert to dictionary with computed properties included."""
        d = asdict(self)
        d["status"] = self.status
        d["output_completeness"] = self.output_completeness
        return d


class ServiceHealthAnalyzer:
    """Analyzes service outputs for health status.

    Works with any service by reading from the standard phase directory
    structure. No service-specific code needed. A container can write in the
    folders read here: a log is read through no link that stands there, and
    counts as missing when one does.
    """

    def __init__(self):
        """Initialize the analyzer."""
        self.logger = logging.getLogger(__name__)
        # The places a WARNING has named that hold something else than a log
        self._refused_places: Set[str] = set()

    def analyze_service(
        self,
        service_name: str,
        service_type: str,
        log_dir: Path,
        output_patterns: Optional[List] = None,
        restart_count: Optional[int] = None,
        container_exit_code: Optional[int] = None,
        violation_reported: bool = False,
        run_dir: Optional[Path] = None,
    ) -> ServiceHealth:
        """Analyze a single service's outputs.

        The exit code is the one that the start script's log names for the
        program's last run. The container's own counts for a service that Docker
        restarted, whose program did not run or whose log names no end; a code
        in the program's own output counts only when there is no such log. The
        error summary holds why the program did not run or which error ended it,
        the number of restarts and the first error, those there are.

        A log that is a link or a named pipe, or that lies below a link, counts
        as missing, and so does such a phase folder or ``log_dir`` itself. A
        WARNING names the place, once for each analyzer. The size of the logs and
        the number of output files still count a link, whose target is not read.

        Args:
            service_name: Name of the service.
            service_type: "iut" or "tester".
            log_dir: Root log directory for this service.
            output_patterns: Optional list of (type, glob_pattern) tuples. A
                ``{service_name}`` in a pattern stands for the service's name.
            restart_count: How many times Docker restarted the container, or
                None when that was not read.
            container_exit_code: The code of the container's last exit, or
                None while it is up or when it was not read.
            violation_reported: Whether the service is a tester whose analysis
                reported a violation: its exit code 1 then fails nothing.
            run_dir: The folder of the test's run, which holds ``log_dir`` and
                which no container can replace. No link below it is followed.
                None, or a folder that does not hold ``log_dir``, stands for
                the one right above ``log_dir``.

        Returns:
            ServiceHealth with analysis results.
        """
        health = ServiceHealth(
            service_name=service_name,
            service_type=service_type,
            violation_reported=violation_reported,
        )

        if log_dir:
            if run_dir not in log_dir.parents:
                run_dir = log_dir.parent
            try:
                names_below(run_dir, log_dir)
            except RefusedPlaceError as e:
                self._warn_of_refused_place(e)
                return health
            except OSError:
                pass  # What is asked below says what becomes of it

        if not log_dir or not log_dir.exists():
            self.logger.debug(
                "Log directory not found for %s: %s", service_name, log_dir
            )
            return health

        health.phases_completed = self._check_phase_completeness(log_dir, run_dir)
        health.log_size_bytes = self._compute_log_size(log_dir)

        # Parse compilation status from compile phase
        health.compilation_succeeded = self._check_compilation(log_dir, run_dir)

        # Parse exit code and crash status from runtime/test phases
        exit_code, crashed = self._extract_exit_info(log_dir, run_dir)
        health.exit_code = exit_code
        health.crashed = crashed

        end = _ProgramEnd()
        messages = self._read_messages(
            log_dir / f"{service_name}_entrypoint.log", run_dir
        )
        shared = None
        if messages is None:
            shared = self._read_messages(log_dir.parent / _SHARED_LOG, run_dir)
        if messages is not None or shared is not None:
            # The start script kept a log: what the program prints is no code
            health.exit_code = None
        if messages:
            started = any(m.startswith(_RUN_COMMAND_STARTS) for m in messages)
            if not started:
                health.phases_completed["runtime"] = False
            health.not_run_reason = self._find_not_run_reason(
                messages, started, log_dir, run_dir, container_exit_code
            )
            end = self._find_program_end(messages, service_name, container_exit_code)
        elif shared:
            end, health.not_run_reason = self._find_end_in_shared_log(
                shared, service_name
            )
            if health.not_run_reason:
                health.phases_completed["runtime"] = False

        health.restart_count = restart_count
        self._set_exit_code(health, end, container_exit_code)

        health.stderr_errors = self._collect_stderr_errors(log_dir, run_dir)
        health.error_summary = self._summarize_errors(
            health, self._describe_error(health, end, container_exit_code)
        )

        # Check output artifacts
        if output_patterns:
            found, expected = self._check_output_patterns(
                log_dir, output_patterns, service_name
            )
            health.output_files_found = found
            health.output_files_expected = expected
            health.has_output_artifacts = found > 0
        else:
            # Fallback: check if any non-log files exist
            non_log = [
                f
                for f in log_dir.rglob("*")
                if f.is_file() and f.suffix not in (".log", ".err")
            ]
            health.has_output_artifacts = len(non_log) > 0
            health.output_files_found = len(non_log)

        return health

    def analyze_all_services(
        self,
        services_managers: Iterable["IServiceManager"],
        get_log_dir_func: Callable[[str], Path],
        testers_with_a_violation: Collection[str] = (),
        run_dir: Optional[Path] = None,
    ) -> List[ServiceHealth]:
        """Analyze all services provided by environment managers.

        Args:
            services_managers: Iterable of service manager objects with
                service_name, get_output_patterns(), and service type info.
                The container state a manager recorded is read too.
            get_log_dir_func: Callable(service_name) -> Path returning
                the log directory for a given service.
            testers_with_a_violation: Names of the testers whose analysis
                reported a violation.
            run_dir: The folder of the test's run, as for analyze_service.

        Returns:
            List of ServiceHealth results.
        """
        results = []
        for sm in services_managers:
            service_name = getattr(sm, "service_name", str(sm))
            service_type = self._detect_service_type(sm)

            log_dir = get_log_dir_func(service_name)

            patterns = None
            if hasattr(sm, "get_output_patterns"):
                try:
                    patterns = sm.get_output_patterns()
                except Exception as e:
                    self.logger.warning(
                        "Failed to get output patterns for %s: %s. "
                        "Health analysis will skip output completeness checking.",
                        service_name,
                        e,
                    )

            health = self.analyze_service(
                service_name,
                service_type,
                log_dir,
                patterns,
                restart_count=_integer(getattr(sm, "container_restart_count", None)),
                container_exit_code=_integer(
                    getattr(sm, "container_last_exit_code", None)
                ),
                violation_reported=service_name in testers_with_a_violation,
                run_dir=run_dir,
            )
            results.append(health)

        return results

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _warn_of_refused_place(self, error: RefusedPlaceError) -> None:
        """Name a place that is not read in a WARNING, unless one did before."""
        if error.reason not in self._refused_places:
            self._refused_places.add(error.reason)
            self.logger.warning(
                "%s: it is not read, and counts as missing", error.reason
            )

    def _read_log(
        self, log_file: Path, run_dir: Path, encoding: Optional[str] = None
    ) -> str:
        """Return a log's text, read through no link below the run's folder.

        Args:
            log_file: The log, below ``run_dir``.
            run_dir: The folder of the test's run, as for analyze_service.
            encoding: The log's encoding; None for the locale's.

        Returns:
            The text, with a mark in the place of what cannot be decoded.

        Raises:
            FileNotFoundError: When there is no such log, or when a link or a named
                pipe stands in its place, which a WARNING then names.
            OSError: When the log cannot be read.
        """
        opener = opener_below(run_dir)
        try:
            with open(
                log_file, encoding=encoding, errors="replace", opener=opener
            ) as f:
                return f.read()
        except RefusedPlaceError as e:
            self._warn_of_refused_place(e)
            raise FileNotFoundError(e.reason) from e
        except ValueError as e:
            # No file has the name of a service that starts with / or holds a NUL
            raise FileNotFoundError(str(e)) from e

    def _read_messages(self, log_file: Path, run_dir: Path) -> Optional[List[str]]:
        """Return what a start script logged, without its timestamps.

        The log grows across the restarts of a container. The further lines of a
        message that holds a newline carry no timestamp and are left out. A last
        line without a newline was cut, perhaps inside a number: it is left out
        too, unless it says that the run command was started.

        Args:
            log_file: The log.
            run_dir: The folder of the test's run, as for analyze_service.

        Returns:
            The messages in order, none when the log cannot be read or holds no
            line of the script, or None when there is no such log.
        """
        try:
            content = self._read_log(log_file, run_dir, encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            try:
                return [] if log_file.is_file() else None
            except OSError:
                return None
        lines = content.split("\n")
        if _RUN_COMMAND_STARTS not in lines[-1]:
            lines.pop()
        matches = (_ENTRYPOINT_LINE.match(line) for line in lines)
        return [match.group(1) for match in matches if match]

    @staticmethod
    def _find_program_end(
        messages: List[str], service_name: str, container_exit_code: Optional[int]
    ) -> _ProgramEnd:
        """Read how the program ended in the entrypoint's last attempt.

        The closing line names the program's code. Before the entrypoint wrote
        it, the line logged right after the program ended does, and none is
        logged there after a 0. A critical post-run command that fails ends the
        entrypoint with a code of its own and without a closing line.

        Args:
            messages: What the service's entrypoint logged.
            service_name: Name of the service, as the closing line names it.
            container_exit_code: The code of the container's last exit, or
                None while it is up or when it was not read.

        Returns:
            The end, all unset when the attempt's program did not run or still
            ran.
        """
        starts = [i for i, m in enumerate(messages) if m.startswith(_ATTEMPT_START)]
        attempt = messages[starts[-1] :] if starts else messages
        stopped = _STOP_PASSED_ON in attempt
        if stopped:
            attempt = attempt[: attempt.index(_STOP_PASSED_ON)]
        after = None
        if _POST_RUN_STARTS in attempt:
            place = attempt.index(_POST_RUN_STARTS)
            attempt, after = attempt[:place], attempt[place + 1 :]
        runs = [i for i, m in enumerate(attempt) if m.startswith(_RUN_COMMAND_STARTS)]

        closing = f"Service '{service_name}' entrypoint complete"
        for message in reversed(after or []):
            if message == f"All commands executed successfully. {closing}.":
                return _ProgramEnd(0, ended=True)
            code = _code_between(message, f"{closing} with errors (exit code: ", ").")
            if code is not None:
                return _ProgramEnd(code, ended=True)
        if not runs:
            return _ProgramEnd()

        lines = [m for m in attempt[runs[-1] :] if m.startswith(_COMMAND_ENDED)]
        if lines:
            named = _ENDED_WITH.fullmatch(lines[-1])
            code = int(named[1]) & 255 if named else _ENDED_AS.get(lines[-1])
            if lines[-1].startswith(_TIMED_OUT):
                code = _TIME_LIMIT_CODE
        elif after is not None:
            code = 0
        else:
            return _ProgramEnd(running=True, stopped=stopped)
        note = None
        if after is not None and container_exit_code not in (None, code):
            failure = f"ERROR: Command failed with exit status {container_exit_code}"
            if failure in after:
                note = f"a post-run command ended with {container_exit_code}"
            else:
                note = f"the container ended with {container_exit_code}"
        return _ProgramEnd(code, ended=True, step_note=note)

    @staticmethod
    def _find_end_in_shared_log(
        messages: List[str], service_name: str
    ) -> Tuple[_ProgramEnd, Optional[str]]:
        """Read how a service of a Localhost test ended in the log all share.

        The script ends no service because of another one, and PANTHER stops the
        container after the grade: a service that still runs has no line here
        that says it ended.

        Args:
            messages: What the script logged for all services.
            service_name: Name of the service, as the lines name it.

        Returns:
            The program's end, and why the program did not run, None when it ran
            or nothing says that the service ended. A shell that could not find or
            execute it gives the code and the reason of a Docker Compose service.
        """
        command_end = f"The command of {service_name} ended with exit status "
        code = last_code = None
        ended = False
        for message in messages:
            if message.startswith(command_end):
                ended, code = True, _code_between(message, command_end)
            elif message.startswith(f"{service_name} ended with exit status "):
                last_code = _code_between(
                    message, f"{service_name} ended with exit status "
                )
        if ended:
            note = None
            if code is None:
                code = last_code
            elif last_code not in (None, code):
                note = f"a post-run command ended with {last_code}"
            for line in _NOT_EXECUTED:
                if code == _ENDED_AS[line]:
                    return _ProgramEnd(code), line.removeprefix(_ERROR)
            return _ProgramEnd(code, ended=True, step_note=note), None
        if last_code is None:
            return _ProgramEnd(), None

        reason = (
            f"The start script ended with exit status {last_code} before the "
            "command ended"
        )
        for message in messages:
            if message == f"{service_name} has no command to run":
                reason = "The service has no command to run"
            elif message.startswith(f"{service_name}: "):
                failure = message.removeprefix(f"{service_name}: ")
                step = _CRITICAL_STEP.match(failure)
                # The step's text stays in the log: it may hold a secret
                reason = (
                    f"Critical {step[1]} failed with exit status {last_code}"
                    if step
                    else failure[:1].upper() + failure[1:]
                )
        return _ProgramEnd(last_code), reason

    @staticmethod
    def _set_exit_code(
        health: ServiceHealth,
        end: _ProgramEnd,
        container_exit_code: Optional[int],
    ) -> None:
        """Set a service's exit code, the note beside it, and whether it crashed.

        A container's 0 never replaces a code found in the logs.

        Args:
            health: The service's health, with what its logs told, its restart
                count and whether it is a tester that reported a violation.
            end: What the start script's log says of the program's end.
            container_exit_code: The code of the container's last exit, or
                None while it is up or when it was not read.
        """
        restarted = (health.restart_count or 0) > 0
        if end.stopped:
            return
        if end.ended and not restarted and not health.not_run_reason:
            health.exit_code = end.code
        elif container_exit_code or health.exit_code is None:
            health.exit_code = container_exit_code
            if container_exit_code is None and not restarted:
                health.exit_code = end.code
        if health.not_run_reason:
            return

        # The program's own words may hold a 124 that no record knows
        if health.exit_code == _TIME_LIMIT_CODE:
            health.time_limit_reached = health.exit_code in (
                end.code,
                container_exit_code,
            )
        notes = []
        if health.ended_at_a_violation:
            notes.append(_VIOLATION_NOTE)
        elif health.time_limit_reached:
            notes.append("time limit")
        if end.step_note and health.exit_code is not None and not restarted:
            notes.append(end.step_note)
        health.exit_note = "; ".join(notes) or None
        if health.exit_code in _CRASH_CODES:
            health.crashed = True

    @staticmethod
    def _describe_error(
        health: ServiceHealth, end: _ProgramEnd, container_exit_code: Optional[int]
    ) -> Optional[str]:
        """Say which exit code failed a service whose run command was started.

        A time limit that the timeout command refuses ends the run command with
        125 before the program runs, so the text names no program.

        Args:
            health: The service's health, with its exit code.
            end: What the start script's log says of the program's end.
            container_exit_code: The code of the container's last exit, or
                None while it is up or when it was not read.

        Returns:
            The text, or None when the code failed nothing, another reason says
            why the program did not run or only its own output names the code.
        """
        code = health.exit_code
        if health.not_run_reason or not health.ended_with_an_error:
            return None
        if end.ended and code == end.code:
            who, when = "run command", ""
        elif code == container_exit_code:
            who = "container"
            when = " while the run command ran" if end.running else ""
        else:
            return None
        signal = _SIGNALS.get(code - 128)
        named = f" (signal {code - 128}, {signal})" if signal else ""
        return f"The {who} ended with exit code {code}{named}{when}"

    @staticmethod
    def _messages_to_the_failure(messages: List[str]) -> List[str]:
        """Return an attempt's messages up to the failure that ended it.

        The attempt is the entrypoint's last one, or the one before when Docker
        restarted the container and the new attempt has neither logged a failure
        nor started the run command. The new attempt has then just begun, or it
        ended without saying why; the messages do not tell which. What follows
        the start of the post-run commands is left out: they run after a failed
        command too.

        Returns:
            The messages, the failure last, or an empty list when the attempt
            shows none.
        """
        starts = [i for i, m in enumerate(messages) if m.startswith(_ATTEMPT_START)]
        end = len(messages)
        for start in reversed([0, *starts][-2:]):
            attempt = messages[start:end]
            if _POST_RUN_STARTS in attempt:
                attempt = attempt[: attempt.index(_POST_RUN_STARTS)]
            if attempt and attempt[-1].startswith(_FAILURES):
                return attempt
            if any(m.startswith(_RUN_COMMAND_STARTS) for m in attempt):
                return []
            end = start
        return []

    def _find_not_run_reason(
        self,
        messages: List[str],
        started: bool,
        log_dir: Path,
        run_dir: Path,
        container_exit_code: Optional[int],
    ) -> Optional[str]:
        """Say why the service's program did not run.

        The entrypoint exports its log function, so a command that calls it can
        write one of the lines read here itself.

        Args:
            messages: What the service's entrypoint logged.
            started: Whether one of them says the run command was started.
            log_dir: Root log directory for the service.
            run_dir: The folder of the test's run, as for analyze_service.
            container_exit_code: The code of the container's last exit, or
                None while it is up or when it was not read.

        Returns:
            The reason, or None when the run command was started and the shell
            could find and execute it.
        """
        failed = self._messages_to_the_failure(messages)
        if started:
            if failed and failed[-1] in _NOT_EXECUTED:
                return failed[-1].removeprefix(_ERROR)
            return None
        if not failed:
            # An exit in a phase command, or a kill, leaves no line that says so
            if container_exit_code is not None:
                return (
                    f"The entrypoint ended with exit code {container_exit_code} "
                    "before it started the run command"
                )
            return "The run command had not started when the outputs were read"

        failure = failed.pop().removeprefix(_ERROR)
        if failure.startswith("Command not run: "):
            # The error above it names the service that did not resolve
            errors = [m for m in failed if m.startswith(_ERROR)]
            return errors[-1].removeprefix(_ERROR) if errors else failure
        if failure.startswith("ldd command failed"):
            detail = self._read_ldd_error(log_dir, run_dir)
            return f"ldd command failed: {detail}" if detail else failure
        if failure.startswith("Command failed with exit status "):
            exits = [m for m in map(_COMMAND_EXIT.match, failed) if m]
            return exits[-1].group() if exits else failure
        return failure

    def _read_ldd_error(self, log_dir: Path, run_dir: Path) -> Optional[str]:
        """Return the first error ldd printed about the program, if any.

        The lines that start with ``+`` are the shell's trace, which a program
        ldd accepts leaves too.
        """
        try:
            content = self._read_log(
                log_dir / "runtime" / "ldd_error.log", run_dir, encoding="utf-8"
            )
        except OSError:
            return None
        lines = (line.strip() for line in content.split("\n"))
        return next((line for line in lines if line and line[0] != "+"), None)

    @staticmethod
    def _summarize_errors(
        health: ServiceHealth, error: Optional[str] = None
    ) -> Optional[str]:
        """Return the text the reports show for a service's errors, if any.

        A long reason is cut so that the number of restarts stands.

        Args:
            health: The service's health, with its restarts and its errors.
            error: Which exit code failed a program that ran, or None.

        Returns:
            The text, or None when there is nothing to say.
        """
        parts = [error] if error else []
        restarts = health.restart_count or 0
        if restarts > 0:
            times = "time" if restarts == 1 else "times"
            parts.append(f"Docker restarted it {restarts} {times}")
        if health.not_run_reason:
            room = ERROR_SUMMARY_CHARS - sum(len(part) + len("; ") for part in parts)
            parts.insert(0, health.not_run_reason[:room])
        parts.extend(health.stderr_errors[:1])
        return "; ".join(parts)[:ERROR_SUMMARY_CHARS] or None

    def _check_phase_completeness(
        self, log_dir: Path, run_dir: Path
    ) -> Dict[str, bool]:
        """Tell, for each standard phase, whether it left real output.

        The entrypoint creates an empty stdout.log and stderr.log in every
        phase folder before anything runs, so a phase is complete only when a
        file in its folder is not empty, or when one of its commands wrote a
        ``cmd-<n>-status.txt`` file. A link counts as no output, and a phase
        whose folder is one counts as incomplete.
        """
        completed = {}
        for phase in STANDARD_PHASES:
            phase_dir = log_dir / phase
            completed[phase] = False
            try:
                names = names_below(run_dir, phase_dir)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except RefusedPlaceError as e:
                self._warn_of_refused_place(e)
                continue
            except OSError as e:
                # The system was given one name at a time: the error names the path
                raise OSError(e.errno, e.strerror, str(phase_dir)) from None
            completed[phase] = any(self._is_phase_output(phase_dir / n) for n in names)
        return completed

    @staticmethod
    def _is_phase_output(path: Path) -> bool:
        """Tell whether an entry of a phase folder, not a link, shows it ran."""
        if os.path.islink(path):
            return False
        if re.fullmatch(r"cmd-\d+-status\.txt", path.name):
            return True
        try:
            return path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    def _compute_log_size(self, log_dir: Path) -> int:
        total = 0
        for f in log_dir.rglob("*.log"):
            try:
                total += f.stat().st_size
            except OSError:
                pass
        return total

    def _check_compilation(self, log_dir: Path, run_dir: Path) -> bool:
        """Check if compilation succeeded using multiple sources.

        Checks (in priority order):
        1. compilation_status.txt -- explicit success/failure marker
        2. stdout.log -- exit codes from command execution
        3. stderr.log -- error pattern matching (original logic)
        """
        compile_dir = log_dir / "compile"

        # 1. Check compilation_status.txt (most authoritative)
        status_file = compile_dir / "compilation_status.txt"
        try:
            content = self._read_log(status_file, run_dir).lower()
            if "failed" in content:
                return False
            if "succeeded" in content:
                return True
        except OSError:
            pass

        # 2. Check stdout.log for non-zero exit codes (last 8KB for performance)
        stdout_log = compile_dir / "stdout.log"
        try:
            content = self._read_log(stdout_log, run_dir)[-8192:]
            # Look for "completed with exit code: N" where N != 0
            for match in re.finditer(r"completed with exit code:\s*(\d+)", content):
                if int(match.group(1)) != 0:
                    return False
        except OSError:
            pass

        # 3. Check stderr.log for error patterns (original logic)
        stderr_log = compile_dir / "stderr.log"
        try:
            content = self._read_log(stderr_log, run_dir)
            fail_indicators = [
                "error:",
                "fatal error",
                "compilation failed",
                "make: ***",
            ]
            if any(ind in content.lower() for ind in fail_indicators):
                return False
        except OSError:
            pass

        return True

    def _extract_exit_info(
        self, log_dir: Path, run_dir: Path
    ) -> Tuple[Optional[int], bool]:
        """Extract exit code and crash status from runtime/test logs."""
        exit_code = None
        crashed = False

        for phase in ("test", "runtime"):
            for log_name in ("stdout.log", "stderr.log"):
                log_path = log_dir / phase / log_name
                try:
                    content = self._read_log(log_path, run_dir)[-4096:]
                except OSError:
                    continue

                # Check for crash signals
                if any(
                    p.search(content)
                    for p in ERROR_PATTERNS[
                        :4
                    ]  # SIGSEGV, SIGABRT, core dumped, segfault
                ):
                    crashed = True

                # Extract exit code
                if exit_code is None:
                    for pattern in EXIT_CODE_PATTERNS:
                        m = pattern.search(content)
                        if m:
                            exit_code = int(m.group(1))
                            break

        return exit_code, crashed

    # Known non-error patterns that appear in stderr but are normal operation
    _STDERR_SKIP_PATTERNS = [
        re.compile(r"^(?:\+\s|\+\+\s)"),  # bash set -x trace lines
        re.compile(r"ser-open_field:", re.IGNORECASE),  # Ivy serialization trace
        re.compile(r"deser-open_field:", re.IGNORECASE),  # Ivy deserialization trace
        re.compile(r"PTLS_ERROR_IN_PROGRESS", re.IGNORECASE),  # normal TLS handshake
        re.compile(r"PICOTLS RETURNED PTLS_ERROR_IN_PROGRESS"),  # picotls handshake
    ]

    def _collect_stderr_errors(
        self, log_dir: Path, run_dir: Path, max_errors: int = 10
    ) -> List[str]:
        errors = []
        for phase in STANDARD_PHASES:
            stderr_log = log_dir / phase / "stderr.log"
            try:
                content = self._read_log(stderr_log, run_dir)
            except OSError:
                continue

            for pattern in ERROR_PATTERNS:
                for match in pattern.finditer(content):
                    # Get the full line containing the match
                    start = content.rfind("\n", 0, match.start()) + 1
                    end = content.find("\n", match.end())
                    if end == -1:
                        end = len(content)
                    line = content[start:end].strip()
                    # Skip known non-error patterns (bash traces, protocol traces)
                    if any(sp.search(line) for sp in self._STDERR_SKIP_PATTERNS):
                        continue
                    if line and line not in errors:
                        errors.append(line[:500])
                        if len(errors) >= max_errors:
                            return errors
        return errors

    def _check_output_patterns(
        self, log_dir: Path, patterns: list, service_name: str
    ) -> Tuple[int, int]:
        """Count found vs expected output patterns.

        A ``{service_name}`` in a pattern stands for the service's name, each
        character of which is taken literally. An empty file counts as found, so
        a count does not say that a program wrote anything: the start script of
        Docker Compose or of Localhost creates most listed files before the
        program runs.

        Supports both 2-tuples ``(type, pattern)`` and 3-tuples
        ``(type, pattern, required)``.  Only patterns marked as
        ``required=True`` count toward the expected total.  If no
        pattern has the required flag, all patterns are counted
        (backwards-compatible behaviour).
        """
        has_required_flag = any(len(p) >= 3 for p in patterns)

        expected = 0
        found = 0
        for pattern_tuple in patterns:
            glob_pattern = pattern_tuple[1].replace(
                "{service_name}", glob.escape(service_name)
            )
            required = pattern_tuple[2] if len(pattern_tuple) >= 3 else False

            try:
                matched = bool(list(log_dir.rglob(glob_pattern)))
            except (OSError, NotImplementedError):
                # The name is too long for a file, or starts with /
                matched = False

            if has_required_flag:
                # Only required patterns contribute to the completeness metric
                if required:
                    expected += 1
                    if matched:
                        found += 1
            else:
                # Legacy: all patterns count
                expected += 1
                if matched:
                    found += 1
        return found, expected

    def _detect_service_type(self, sm) -> str:
        # Check for tester interface
        try:
            from panther.plugins.services.testers.tester_interface import ITesterManager

            if isinstance(sm, ITesterManager):
                return "tester"
        except ImportError:
            pass

        # Check for service config type attribute
        if hasattr(sm, "service_config_to_test"):
            impl = getattr(sm.service_config_to_test, "implementation", None)
            if impl:
                impl_type = getattr(impl, "type", None)
                if impl_type:
                    type_str = getattr(impl_type, "value", str(impl_type)).lower()
                    if type_str == "tester":
                        return "tester"

        return "iut"
