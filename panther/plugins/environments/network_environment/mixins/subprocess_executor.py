"""Mixin for standardized subprocess execution with logging."""

import errno
import os
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import AbstractSet, Dict, FrozenSet, List, Optional, Tuple, Union

from panther.config.core.utils.sensitive_keys import (
    TAKEN_IN_PLACEHOLDER,
    is_sensitive_key,
    mask_json_strings,
)
from panther.core.command_processor import masked_output
from panther.core.exceptions.fast_fail import DockerComposeException
from panther.plugins.environments.network_environment.link_safe_copy import (
    RefusedPlaceError,
    opener_below,
)

# How many of stderr's last lines execute_with_logging logs when a command fails
STDERR_TAIL_LINES = 10
# How many characters of those lines it keeps, the last ones
STDERR_TAIL_CHARS = 2000

# A background monitor's thread runs docker commands through the same executor
# as the main thread, so the command logs they share are appended under one lock
_COMMAND_LOG_LOCK = threading.Lock()

# How the opening of a command log fails when a container takes away what
# stands in its place just then, or swaps it for a link or for a named pipe, or
# swaps the folder of the logs for a link (ENOTDIR)
_SWAPPED_PLACE_ERRORS = (errno.ENOENT, errno.ELOOP, errno.ENXIO, errno.ENOTDIR)

# The program names whose failure raises DockerComposeException (fast-fail)
DOCKER_PROGRAMS = ("docker", "docker-compose")


def _runs_docker(command: List[str]) -> bool:
    """Tell whether a command's program is docker or docker-compose."""
    return os.path.basename(command[0]) in DOCKER_PROGRAMS


# The place of a value in Docker Compose's file, with a limit: a text that opens
# these messages over and over on one line would take a long time without one
_PLACE = r"[^\n]{1,500}?"

# What Docker Compose says of a value in its file that it cannot read. With a
# compose-go older than 1.3 the value stands in quotes before the advice. With any
# other it follows, whole or its ${NAME?text}'s text, up to the next message or the
# end.
_REFUSED_VALUE = re.compile(
    rf"(?P<quoted_said>invalid interpolation format for (?P<quoted_path>{_PLACE}): )"
    r"""(?:"(?:\\.|[^"\\\n])*")(?=\. You may need to escape any \$)"""
    rf"|(?P<said>invalid interpolation format for (?P<format_path>{_PLACE})\.\s+"
    r"You may need to escape any \$ with another \$\.\s+"
    rf"|error while interpolating (?P<other_path>{_PLACE}): )"
    r"(?P<value>.+?)"
    r"(?=\n(?:invalid interpolation format for |error while interpolating |time=)|\Z)",
    re.DOTALL,
)
_UNSET_VARIABLE = re.compile(
    r"""(?P<said>The \\?")(?P<name>\w+)(?=\\?" variable is not set)"""
)


def masked_compose_output(
    text: str,
    secret_bearing: AbstractSet[str] = frozenset(),
    cut_from_secrets: AbstractSet[str] = frozenset(),
) -> str:
    """Mask what Docker Compose prints, in which it quotes values of its file.

    Compose names the place of a value it refuses, such as
    ``services.client.environment.DB_PASSWORD``, and prints the value alone, so
    the place tells whether to hide it. ``masked_output`` reads all the rest.

    Args:
        text: What Compose printed.
        secret_bearing: The variables that take in a secret from another one.
        cut_from_secrets: The names that are a part of a secret's own text, as
            ``names_cut_from_secrets`` finds them; Compose warns that no variable
            of that name is set.

    Returns:
        The masked text.
    """

    def without_value(match: re.Match) -> str:
        said = match["quoted_said"] or match["said"]
        path = match["quoted_path"] or match["format_path"] or match["other_path"]
        name = path.partition(".environment.")[2] or path.rpartition(".")[2]
        if is_sensitive_key(name) or name in secret_bearing:
            return said + TAKEN_IN_PLACEHOLDER
        return match[0]

    def without_name(match: re.Match) -> str:
        cut = match["name"] in cut_from_secrets
        return match["said"] + TAKEN_IN_PLACEHOLDER if cut else match[0]

    text = _REFUSED_VALUE.sub(without_value, text)
    text = _UNSET_VARIABLE.sub(without_name, text)
    return masked_output(text, secret_bearing=secret_bearing)


def _decoded(output) -> Optional[str]:
    """Return a timed-out call's partial output as text, bad bytes replaced."""
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output


@dataclass
class CommandResult:
    """Result of a subprocess command execution."""

    returncode: int
    stdout: str
    stderr: str
    duration: float
    command: List[str]


class SubprocessExecutorMixin:
    """Mixin providing standardized subprocess execution with consistent error handling and logging.

    This mixin eliminates duplicated subprocess execution patterns across network environments.
    """

    # What a container left in the places of command logs, each said once
    _refused_command_logs: FrozenSet[str] = frozenset()

    # The variables of the services that take in a secret from another variable,
    # for an environment that finds them; the logs of docker commands hide them
    secret_bearing: AbstractSet[str] = frozenset()

    # The names that a secret's own text seems to expand, which Docker Compose
    # prints when it reads a dollar in the secret as the start of a variable
    cut_from_secrets: AbstractSet[str] = frozenset()

    def execute_command(
        self,
        command: List[str],
        timeout: Optional[float] = None,
        capture_output: bool = True,
        check: bool = True,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        log_prefix: Optional[str] = None,
    ) -> CommandResult:
        """Execute a command with standardized error handling and logging.

        Output is read as UTF-8 whatever the host's encoding: a byte that is not
        valid UTF-8 becomes U+FFFD instead of raising.

        With ``log_prefix``, each call's output is appended to the command's log
        files, a timed-out call's partial output too. A failed command logs its
        exit code and stderr at ERROR, and is not logged again as an execution
        failure.

        Args:
            command: Command and arguments to execute
            timeout: Command timeout in seconds
            capture_output: Whether to capture stdout/stderr
            check: Whether to raise exception on non-zero return code
            cwd: Working directory for command execution
            env: Environment variables for command
            log_prefix: Prefix for log files (e.g., "docker_build")

        Returns:
            CommandResult with execution details

        Raises:
            subprocess.CalledProcessError: If check=True and a command other
                than docker or docker-compose fails
            DockerComposeException: If check=True and docker or docker-compose
                fails
            subprocess.TimeoutExpired: If command exceeds timeout
            ValueError: If command contains security risks
        """
        # Input validation for security
        if not command:
            raise ValueError("Command cannot be empty")

        if not isinstance(command, list):
            raise ValueError("Command must be a list of strings, not a single string")

        # Check for potentially dangerous command patterns
        for cmd_part in command:
            if not isinstance(cmd_part, str):
                raise ValueError(
                    f"All command parts must be strings, got {type(cmd_part)}"
                )

        start_time = time.time()

        self.logger.debug(f"Executing command: {' '.join(command)}")
        if cwd:
            self.logger.debug(f"Working directory: {cwd}")

        try:
            # Execute command
            result = subprocess.run(
                command,
                capture_output=capture_output,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,  # We'll handle the check ourselves
                cwd=cwd,
                env=env,
            )
        except subprocess.TimeoutExpired as e:
            self.logger.error(
                f"Command timed out after {timeout}s: {' '.join(command)}"
            )
            if log_prefix and hasattr(self, "output_dir"):
                self._write_command_logs(
                    log_prefix,
                    command,
                    f"timed out after {e.timeout} s",
                    _decoded(e.stdout),
                    _decoded(e.stderr),
                )
            raise
        except Exception as e:
            self.logger.error(f"Command execution failed: {e}")
            raise

        duration = time.time() - start_time

        # Log output if prefix provided
        if log_prefix and hasattr(self, "output_dir"):
            self._write_command_logs(
                log_prefix,
                command,
                f"exit {result.returncode}",
                result.stdout,
                result.stderr,
            )

        # Create CommandResult
        cmd_result = CommandResult(
            returncode=result.returncode,
            stdout=result.stdout if capture_output else "",
            stderr=result.stderr if capture_output else "",
            duration=duration,
            command=command,
        )

        # Check return code if requested
        if check and result.returncode != 0:
            self.logger.error(
                f"Command failed with return code {result.returncode}: "
                f"{' '.join(command)}"
            )
            shown_stdout, shown_stderr = self._shown_streams(
                command, result.stdout, result.stderr
            )
            if shown_stderr:
                self.logger.error(f"Error output: {shown_stderr}")

            # A docker or docker-compose failure triggers fast-fail
            if _runs_docker(command):
                raise DockerComposeException(
                    f"Docker command failed with return code {result.returncode}",
                    " ".join(command),
                    result.returncode,
                    shown_stdout,
                    shown_stderr,
                )
            # Raise CalledProcessError for non-docker commands
            raise subprocess.CalledProcessError(
                result.returncode, command, result.stdout, result.stderr
            )

        self.logger.debug(
            f"Command completed in {duration:.2f}s with return code {result.returncode}"
        )

        return cmd_result

    def execute_docker_command(
        self,
        docker_args: List[str],
        timeout: Optional[float] = 300,
        check: bool = True,
        log_prefix: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> CommandResult:
        """Execute a Docker command with standard configuration.

        Args:
            docker_args: Arguments to pass to docker command
            timeout: Command timeout (default 5 minutes)
            check: Whether to raise exception on failure
            log_prefix: Prefix for log files
            env: Environment of the command; PANTHER's own when None

        Returns:
            CommandResult from docker command execution
        """
        command = ["docker"] + docker_args
        return self.execute_command(
            command,
            timeout=timeout,
            check=check,
            log_prefix=log_prefix or f"docker_{docker_args[0]}",
            env=env,
        )

    def execute_with_logging(
        self,
        command: List[str],
        stdout_file: str,
        stderr_file: str,
        timeout: Optional[int] = None,
        check: bool = True,
        **kwargs: Union[bool, str, Dict[str, str], None],
    ) -> CommandResult:
        """Execute command and write output to specified log files.

        This method replicates the common pattern of opening log files
        and writing command output to them. When ``check`` is set and the
        command fails, the last ``STDERR_TAIL_LINES`` lines of stderr are also
        logged at ERROR, since Docker prints the error that stopped it last.
        That record keeps only the last ``STDERR_TAIL_CHARS`` characters of
        those lines, saying so when it cuts them; stderr with nothing but
        whitespace logs no record. The record names the stderr file that
        holds all of it; when that file could not be written, the record says
        so and the whole stderr is logged at DEBUG, which reaches the run's
        log file while ``debug_file_logging`` is on. A call that times out writes
        the output it gave before the timeout, then raises. The files are
        written as UTF-8, as the command logs are, and masked as they are; a
        file that cannot be written is reported at WARNING, and the command's own
        result stands.

        Args:
            command: Command to execute
            stdout_file: Path to stdout log file
            stderr_file: Path to stderr log file
            timeout: Command timeout
            check: Whether to raise exception on failure
            **kwargs: Additional arguments for execute_command

        Returns:
            CommandResult from command execution
        """
        # Debug log the file paths
        self.logger.debug(
            f"execute_with_logging called with stdout_file={stdout_file}, type={type(stdout_file)}"
        )
        self.logger.debug(
            f"execute_with_logging called with stderr_file={stderr_file}, type={type(stderr_file)}"
        )

        try:
            result = self.execute_command(
                command,
                timeout=timeout,
                check=False,  # We'll handle the check after writing logs
                **kwargs,
            )
        except subprocess.TimeoutExpired as e:
            # A timed-out call's partial output is kept, then the error stands
            self._write_output_files(
                stdout_file,
                stderr_file,
                *self._shown_streams(command, _decoded(e.stdout), _decoded(e.stderr)),
            )
            raise

        # Masked before it is cut to its last lines: a secret may run over several
        shown_stdout, shown_stderr = self._shown_streams(
            command, result.stdout, result.stderr
        )
        written = self._write_output_files(
            stdout_file, stderr_file, shown_stdout, shown_stderr
        )

        # Check return code if requested
        if check and result.returncode != 0:
            stderr_lines = (shown_stderr or "").rstrip().splitlines()
            tail = "\n".join(stderr_lines[-STDERR_TAIL_LINES:])
            if tail:
                cut = ""
                if len(tail) > STDERR_TAIL_CHARS:
                    tail = tail[-STDERR_TAIL_CHARS:]
                    cut = f", cut to their last {STDERR_TAIL_CHARS} characters"
                # The lines the record leaves out are kept only in the stderr
                # file, so the record says when that file could not be written
                if stderr_file in written:
                    kept = f"all of it in {stderr_file}"
                else:
                    kept = (
                        f"{stderr_file} could not be written; "
                        "all of it is logged at DEBUG"
                    )
                    self.logger.debug(
                        "Stderr of the failed command %s, all of it:\n%s",
                        " ".join(command),
                        shown_stderr.rstrip(),
                    )
                self.logger.error(
                    "Command failed with return code %s: %s\n"
                    "Last lines of stderr%s (%s):\n%s",
                    result.returncode,
                    " ".join(command),
                    cut,
                    kept,
                    tail,
                )
            # A docker or docker-compose failure triggers fast-fail
            if _runs_docker(command):
                raise DockerComposeException(
                    f"Docker command failed with return code {result.returncode}",
                    " ".join(command),
                    result.returncode,
                    shown_stdout,
                    shown_stderr,
                )
            else:
                raise subprocess.CalledProcessError(
                    result.returncode, command, result.stdout, result.stderr
                )

        return result

    def monitor_docker_container(
        self,
        container_name: str,
        expected_count: int = 2,
        timeout: int = 60,
        check_interval: int = 5,
    ) -> bool:
        """Monitor Docker container status.

        Args:
            container_name: Name of container to monitor
            expected_count: Expected number of lines in docker ps output
            timeout: Maximum time to wait
            check_interval: Time between checks

        Returns:
            True if container is running as expected
        """
        start_time = time.time()

        while time.time() - start_time < timeout:
            try:
                result = self.execute_docker_command(
                    ["ps", "-f", f"name={container_name}"],
                    check=True,
                )

                lines = result.stdout.strip().split("\n")
                if len(lines) >= expected_count:
                    self.logger.info(f"Container {container_name} is running")
                    return True

            except Exception as e:
                self.logger.debug(f"Error checking container status: {e}")

            time.sleep(check_interval)

        self.logger.error(f"Container {container_name} did not start within {timeout}s")
        return False

    def _write_output_files(
        self,
        stdout_file: str,
        stderr_file: str,
        stdout: Optional[str],
        stderr: Optional[str],
    ) -> List[str]:
        """Write a call's two streams to execute_with_logging's own files.

        Each file is replaced, its folder made first, as UTF-8. The text comes
        from the command's output decoded to str, which holds no character
        UTF-8 cannot encode; the backslash escape that would write one is only
        a guard. A stream with no output (None) writes an empty file. A file
        that cannot be written, or whose folder cannot be made, is reported at
        WARNING.

        Args:
            stdout_file: Path of the file for standard output.
            stderr_file: Path of the file for standard error.
            stdout: Standard output of the command, or None.
            stderr: Standard error of the command, or None.

        Returns:
            The paths of the files written.
        """
        written = []
        for path, text in ((stdout_file, stdout), (stderr_file, stderr)):
            try:
                folder = os.path.dirname(path)
                if folder:
                    os.makedirs(folder, exist_ok=True)
                with open(path, "w", encoding="utf-8", errors="backslashreplace") as f:
                    f.write(text or "")
            except OSError as err:
                self.logger.warning(
                    "Could not write the command output %s: %s", path, err
                )
                continue
            written.append(path)
            self.logger.debug(f"Command output written to: {path}")
        return written

    def _shown_streams(
        self, command: List[str], *streams: Optional[str]
    ) -> Tuple[Optional[str], ...]:
        """Return a command's output as a log shows it.

        What ``docker logs`` and ``docker inspect`` print holds a container's
        own output and environment, and ``docker compose`` quotes values of the
        file it reads, so these three are masked. The output of any other command
        is shown as it is.

        Args:
            command: Command the output came from.
            *streams: Its standard output, its standard error, or both; None for
                one that was not captured.

        Returns:
            The streams, masked where the command calls for it.
        """
        if not _runs_docker(command):
            return streams
        subcommand = command[1:2]
        program = os.path.basename(command[0])
        if program == "docker-compose" or subcommand == ["compose"]:
            return tuple(
                text
                and masked_compose_output(
                    text, self.secret_bearing, self.cut_from_secrets
                )
                for text in streams
            )
        if subcommand not in (["logs"], ["inspect"]):
            return streams
        mask = mask_json_strings if subcommand == ["inspect"] else masked_output
        return tuple(
            text and mask(text, secret_bearing=self.secret_bearing) for text in streams
        )

    def _write_command_logs(
        self,
        prefix: str,
        command: List[str],
        outcome: str,
        stdout: Optional[str],
        stderr: Optional[str],
    ) -> None:
        r"""Append one call's output to the command's log files, under a header.

        Each stream with output is appended to ``logs/<prefix>.stdout.log`` or
        ``logs/<prefix>.stderr.log`` under the output directory, after one
        line that gives the local time at which the block is written (just
        after the command returned or timed out), the shell-quoted command
        (a newline or carriage return in it shown as ``\n`` or ``\r``, so the
        line stays one line) and the outcome, so that the calls sharing a
        prefix can be told apart. The time is read under the lock the appends
        share, so within one process the times of one file's blocks follow the
        order the blocks were written, unless the clock is set back: the time
        is naive local wall-clock time, so a daylight-saving change can give a
        later block an earlier time. Both streams of one call get the same
        header. Output without a
        final newline gets one. A stream with no output, or not captured
        (None), writes nothing. The files are UTF-8; a character UTF-8 cannot
        hold, such as the escaped byte of an undecodable file name in the
        command, is written as a backslash escape. A log that cannot be
        written is reported at WARNING; the command's own result stands.

        A container can write in the output directory of some environments. A log
        whose place is a link, lies below one or is no plain file is therefore not
        written, and one WARNING names that place, however many calls meet it.
        The same goes for an error that only a place swapped during its opening
        gives. The other stream's log is written all the same.

        The file shows placeholders for the secrets that ``_shown_streams``
        finds in the output of ``docker logs``, ``docker inspect`` and
        ``docker compose``, the values of the variables in ``secret_bearing``
        among them. The output of any other command is written as it is.

        Args:
            prefix: Name of the log files, without the stream's suffix.
            command: Command the output came from.
            outcome: How the call ended, e.g. "exit 0" or "timed out after 5 s".
            stdout: Standard output of the command, or None if not captured.
            stderr: Standard error of the command, or None if not captured.
        """
        if not hasattr(self, "output_dir"):
            return

        stdout, stderr = self._shown_streams(command, stdout, stderr)

        log_dir = os.path.join(self.output_dir, "logs")
        shown = shlex.join(command).replace("\r", "\\r").replace("\n", "\\n")
        problems = []
        try:
            # A link there is refused by the opener below, which names it
            if not os.path.islink(log_dir):
                os.makedirs(log_dir, exist_ok=True)
            with _COMMAND_LOG_LOCK:
                header = (
                    f"===== {datetime.now().isoformat(timespec='milliseconds')} "
                    f"$ {shown} ({outcome}) =====\n"
                )
                for stream, text in (("stdout", stdout), ("stderr", stderr)):
                    if not text:
                        continue
                    if not text.endswith("\n"):
                        text += "\n"
                    log_file = os.path.join(log_dir, f"{prefix}.{stream}.log")
                    try:
                        with open(
                            log_file,
                            "a",
                            encoding="utf-8",
                            errors="backslashreplace",
                            opener=opener_below(Path(self.output_dir)),
                        ) as f:
                            f.write(header + text)
                    except OSError as err:
                        problem = getattr(err, "reason", str(err))
                        if (
                            isinstance(err, RefusedPlaceError)
                            or err.errno in _SWAPPED_PLACE_ERRORS
                        ):
                            if problem in self._refused_command_logs:
                                continue
                            self._refused_command_logs |= {problem}
                            problem += ". It is left alone, and this is said once"
                        # A full disk gives both streams the same text
                        if problem not in problems:
                            problems.append(problem)
        except OSError as err:
            problems.append(str(err))
        for problem in problems:
            self.logger.warning(
                "Could not write the command log %s in %s: %s", prefix, log_dir, problem
            )
