# panther/core/docker_builder/output_parser.py
"""Parse Docker build output into progress-tracked log lines."""

import re
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Deque, Dict, List, Optional, Set, TextIO, Tuple

from panther.core.exceptions.fast_fail import DockerBuildException
from panther.core.utils.logging_mixin import LoggerMixin


class _StepOutput:
    """The output lines of one BuildKit step that can say why it failed.

    Keeps the step's first 3 diagnostic lines, each with the 2 non-blank lines
    printed after it, whatever they are (a later diagnostic included), and the
    step's last 3 lines for a step that printed no diagnostic. A diagnostic
    after the third opens no record of its own. Also keeps the step's BuildKit
    header line and the time of its last output line, to name the step when
    the build ends while it runs.
    """

    DIAGNOSTICS = 3
    FOLLOWING_LINES = 2
    TAIL_LINES = 3

    def __init__(self):
        """Start with no output line seen."""
        self.header: Optional[str] = None
        self.last_output_at: Optional[str] = None
        self.diagnostics: List[List[str]] = []
        self.tail: Deque[str] = deque(maxlen=self.TAIL_LINES)

    def add(self, text: str, is_diagnostic: bool) -> None:
        """Keep one non-blank output line of the step.

        The line is first added to each kept diagnostic that still lacks its
        following lines; a diagnostic line then starts a record of its own
        while fewer than 3 are kept.

        Args:
            text: The line's text, without BuildKit's step number and timestamp.
            is_diagnostic: Whether the line names an error, such as a CMake
                error or a compiler's ``error:``.
        """
        self.tail.append(text)
        for lines in self.diagnostics:
            if len(lines) <= self.FOLLOWING_LINES:
                lines.append(text)
        if is_diagnostic and len(self.diagnostics) < self.DIAGNOSTICS:
            self.diagnostics.append([text])

    def diagnostic_summary(self) -> List[str]:
        """Return the step's diagnostics, without its last lines.

        Returns:
            One entry per diagnostic, its lines joined with `` | ``; empty for
            a step that printed no diagnostic.
        """
        return [" | ".join(lines) for lines in self.diagnostics]

    def summary(self) -> List[str]:
        """Return what the step printed about its failure.

        Returns:
            One entry per diagnostic, its lines joined with `` | ``; or, for a
            step that printed no diagnostic, its last lines, one entry each.
        """
        if self.diagnostics:
            return self.diagnostic_summary()
        return list(self.tail)


class DockerOutputParser(LoggerMixin):
    """Parse Docker build output for progress tracking."""

    # A longer number is no Dockerfile's step count, and could fail to convert
    STEP_PATTERN = re.compile(r"Step (\d{1,6})/(\d{1,6}) : (.+)")
    DOWNLOAD_PATTERN = re.compile(
        r"Downloading.*\[([=>-]+)\]\s+(\d+\.?\d*)([KMG]?B)?\s*/?(\d+\.?\d*)?([KMG]?B)?"
    )
    EXTRACT_PATTERN = re.compile(
        r"Extracting.*\[([=>-]+)\]\s+(\d+\.?\d*)([KMG]?B)?\s*/?(\d+\.?\d*)?([KMG]?B)?"
    )
    PULL_PATTERN = re.compile(r"Pulling from (.+)")
    ALREADY_EXISTS_PATTERN = re.compile(r"Already exists")
    # Selects only the command-output lines that are logged below ERROR: a
    # build's own failure is told by BuildKit's failure lines, not by these words
    ERROR_WORD_PATTERN = re.compile(
        r'(?<!echo\s["\'])(?<!echo\s")(?<!Failed to add )(?<!Failed to build )'
        r'(ERROR|error|Error):|(?<!echo\s["\'])(?<!echo\s")failed'
        r"|Failed(?!\s*to\s*(add|build))|FAILED"
    )
    WARNING_PATTERN = re.compile(r"(WARNING|warning|Warning):")
    BUILD_CONTEXT_PATTERN = re.compile(r"Sending build context.*\s(\d+\.?\d*)([KMG]?B)")
    BUILDKIT_LINE = re.compile(r"^#\d+ ")
    BUILDKIT_STEP_ERROR = re.compile(r"^#(\d+) ERROR:")
    BUILDKIT_STEP_END = re.compile(r"^#(\d+) (?:DONE|CACHED)\b")
    BUILDKIT_OUTPUT = re.compile(r"^#(\d+) (\d+(?:\.\d+)?)(?: (.*))?$")
    BUILDKIT_STEP_HEADER = re.compile(r"^#(\d+) \[")
    BUILDKIT_CACHE_IMPORT = re.compile(r"^#(\d+) importing cache manifest from ")
    BUILDX_CLIENT_ERROR = re.compile(r"^ERROR:")
    BUILD_DIAGNOSTIC = re.compile(
        r"^CMake Error\b|^\S+: (?:fatal )?error:|^error:|\bfatal error:|^E: "
    )

    def __init__(self):
        """Start with no steps seen and no message logged."""
        self.last_progress_update = datetime.now()
        self.build_stage = None
        self.last_significant_message = None
        self._start_build_output()

    def _start_build_output(self) -> None:
        """Forget the step count, last line and BuildKit steps read before."""
        self.total_steps = 0
        self.current_step = 0
        self.last_message = ""
        self._buildkit_seen = False
        self._step_failed = False
        self._cache_imports: Set[str] = set()
        self._step_output: Dict[str, _StepOutput] = {}
        self._failed_step_output: List[str] = []
        self._running_steps: List[str] = []

    def parse_line(self, line: str) -> Optional[Tuple[str, float, str]]:
        """Parse a Docker output line and return (message, progress%, level).

        Only BuildKit's ``#N ERROR:`` line of a failed step, and Buildx's closing
        ``ERROR:`` line once BuildKit progress has started (any ``#N`` line), are
        ERROR. A cache import's ``#N ERROR:`` line is WARNING and counts as no
        failed step: BuildKit builds on without that cache. A failed step's first
        diagnostics, or its last lines, are kept to be logged before its failure
        line. When no step of the build failed (the BuildKit daemon's EOF, a
        cancel), the closing line is preceded by one WARNING per step that has
        neither a ``DONE`` nor an ``ERROR`` line, naming its header and the time
        of its last output line; none of its lines is logged again. A step's kept
        output is dropped on its ``#N DONE`` or ``#N CACHED`` line. A
        ``Warning:`` line is WARNING even when it holds an error word, unless it
        is a step's header, which shows the step's command; another line with an
        error word is DEBUG. A legacy ``Step N/M :`` line sets the step count,
        whatever level it is logged at; one with a number of more than 6 digits
        or a total of 0 is read as any other output line.

        Args:
            line: One line of the build's output.

        Returns:
            Tuple of (message, progress percentage, log level), or None if the
            line should be skipped.
        """
        line = line.strip()
        if not line:
            return None

        if self.BUILDKIT_LINE.match(line):
            self._buildkit_seen = True
            header_match = self.BUILDKIT_STEP_HEADER.match(line)
            if header_match:
                step_output = self._step_output.setdefault(
                    header_match.group(1), _StepOutput()
                )
                if step_output.header is None:
                    step_output.header = line
            output_match = self.BUILDKIT_OUTPUT.match(line)
            if output_match:
                self._record_step_output(
                    output_match.group(1), output_match.group(3), output_match.group(2)
                )
            end_match = self.BUILDKIT_STEP_END.match(line)
            if end_match:
                self._step_output.pop(end_match.group(1), None)
            import_match = self.BUILDKIT_CACHE_IMPORT.match(line)
            if import_match:
                self._cache_imports.add(import_match.group(1))
            failure_match = self.BUILDKIT_STEP_ERROR.match(line)
            if failure_match and failure_match.group(1) in self._cache_imports:
                # BuildKit builds on without a cache it cannot import: no step
                # failed, so a build cut short later still names its running ones.
                # The import itself has ended
                self._step_output.pop(failure_match.group(1), None)
                return (
                    line,
                    self.current_step / max(self.total_steps, 1) * 100,
                    "WARNING",
                )
            if failure_match:
                self._step_failed = True
                self._queue_failed_step_output(failure_match.group(1))
                return (
                    line,
                    self.current_step / max(self.total_steps, 1) * 100,
                    "ERROR",
                )
        elif self._buildkit_seen and self.BUILDX_CLIENT_ERROR.match(line):
            # Buildx's closing ERROR: line, once BuildKit progress has started
            # (any #N line): it ends a build whose step failed, and also a
            # Dockerfile parse error or a BuildKit daemon's EOF
            self._queue_running_steps()
            return (line, self.current_step / max(self.total_steps, 1) * 100, "ERROR")

        # Count a legacy step before the checks that return: its command can hold
        # a warning, an error word or "Sending build context". A total of 0 is no
        # count: a command printed that line
        step_match = self.STEP_PATTERN.match(line)
        if step_match and int(step_match.group(2)) == 0:
            step_match = None
        if step_match:
            self.current_step = int(step_match.group(1))
            self.total_steps = int(step_match.group(2))

        # Check for warnings, before the error words: a warning that says
        # "failed" is still a warning. A step's header shows its command, not
        # what the command printed. It comes alone: an item of more lines is
        # output of the plain builder's step
        is_step_header = "\n" not in line and (
            step_match or self.BUILDKIT_STEP_HEADER.match(line)
        )
        if self.WARNING_PATTERN.search(line) and not is_step_header:
            return (line, self.current_step / max(self.total_steps, 1) * 100, "WARNING")

        # A command's output that holds an error word is no error by itself
        if self.ERROR_WORD_PATTERN.search(line):
            return (line, self.current_step / max(self.total_steps, 1) * 100, "DEBUG")

        # Check for build context
        context_match = self.BUILD_CONTEXT_PATTERN.search(line)
        if context_match:
            size = context_match.group(1)
            unit = context_match.group(2)
            return (f"Sending build context: {size}{unit}", 0, "INFO")

        # Check for step progress
        if step_match:
            step_desc = step_match.group(3)
            progress = (self.current_step / self.total_steps) * 100

            # Extract key information from step description
            if "FROM" in step_desc:
                self.build_stage = "Base image"
                return (
                    f"Step {self.current_step}/{self.total_steps}: Setting base image",
                    progress,
                    "INFO",
                )
            elif "RUN" in step_desc:
                # Truncate long RUN commands
                if len(step_desc) > 80:
                    step_desc = step_desc[:77] + "..."
                return (
                    f"Step {self.current_step}/{self.total_steps}: {step_desc}",
                    progress,
                    "INFO",
                )
            elif "COPY" in step_desc or "ADD" in step_desc:
                return (
                    f"Step {self.current_step}/{self.total_steps}: Adding files",
                    progress,
                    "INFO",
                )
            else:
                return (
                    f"Step {self.current_step}/{self.total_steps}: {step_desc}",
                    progress,
                    "INFO",
                )

        # Check for pull operations
        pull_match = self.PULL_PATTERN.search(line)
        if pull_match:
            image = pull_match.group(1)
            return (
                f"Pulling image: {image}",
                self.current_step / max(self.total_steps, 1) * 100,
                "INFO",
            )

        # Skip "Already exists" messages
        if self.ALREADY_EXISTS_PATTERN.search(line):
            return None

        # Check for download progress
        download_match = self.DOWNLOAD_PATTERN.search(line)
        if download_match:
            # Only report significant download progress (every 10%)
            progress_bar = download_match.group(1)
            progress_pct = (
                len([c for c in progress_bar if c == "="]) / len(progress_bar) * 100
                if progress_bar
                else 0
            )
            if progress_pct % 10 < 1:  # Report at 10% intervals
                size_current = download_match.group(2)
                unit_current = download_match.group(3) or ""
                size_total = download_match.group(4) or ""
                unit_total = download_match.group(5) or ""
                if size_total:
                    return (
                        f"Downloading: {size_current}{unit_current}/{size_total}{unit_total} ({progress_pct:.0f}%)",
                        progress_pct,
                        "DEBUG",
                    )
                else:
                    return (f"Downloading: {progress_pct:.0f}%", progress_pct, "DEBUG")
            return None

        # Check for extract progress
        extract_match = self.EXTRACT_PATTERN.search(line)
        if extract_match:
            # Only report significant extract progress
            progress_bar = extract_match.group(1)
            progress_pct = (
                len([c for c in progress_bar if c == "="]) / len(progress_bar) * 100
                if progress_bar
                else 0
            )
            if progress_pct % 20 < 1:  # Report at 20% intervals for extraction
                return (f"Extracting: {progress_pct:.0f}%", progress_pct, "DEBUG")
            return None

        # Skip redundant messages
        if line == self.last_message:
            return None

        self.last_message = line

        # Skip common verbose messages
        skip_patterns = [
            r"^\s*-+>\s*[a-f0-9]{12}$",  # Docker layer IDs
            r"^Pulling fs layer",
            r"^Waiting",
            r"^Verifying Checksum",
            r"^Download complete",
            r"^Pull complete",
            r"^\s*$",  # Empty lines
        ]

        for pattern in skip_patterns:
            if re.match(pattern, line):
                return None

        # Only return other messages if they seem significant
        if any(
            keyword in line.lower()
            for keyword in ["complete", "success", "built", "tagged", "running"]
        ):
            return (line, self.current_step / max(self.total_steps, 1) * 100, "INFO")

        # Log everything else at TRACE level
        return (line, self.current_step / max(self.total_steps, 1) * 100, "TRACE")

    def _record_step_output(
        self, step: str, text: Optional[str], seconds: Optional[str] = None
    ) -> None:
        """Keep a BuildKit step's output line and its time, for the step's end."""
        step_output = self._step_output.setdefault(step, _StepOutput())
        if seconds is not None:
            step_output.last_output_at = seconds
        text = (text or "").strip()
        if not text:
            return
        step_output.add(text, bool(self.BUILD_DIAGNOSTIC.search(text)))

    def _queue_failed_step_output(self, step: str) -> None:
        """Queue what a failed step printed about its failure, to log at ERROR."""
        step_output = self._step_output.pop(step, None)
        if step_output is not None:
            self._failed_step_output.extend(step_output.summary())

    def _queue_running_steps(self) -> None:
        """Queue a line naming each step the build ended while it ran.

        Only when no step of the build failed: a failed step cancels the
        others, a failed cache import does not. Each line gives the
        step's BuildKit header, cut past 120 characters, and the time of its
        last output line; none of the step's output lines.
        """
        if not self._step_failed:
            for step, step_output in self._step_output.items():
                header = step_output.header or f"#{step}"
                if len(header) > 120:
                    # A RUN header holds the whole command, apt's package list too
                    header = header[:117] + "..."
                if step_output.last_output_at is not None:
                    header += f" (last output at {step_output.last_output_at}s)"
                self._running_steps.append(header)
        self._step_output.clear()

    def _log_failed_step_output(self, task_name: str) -> None:
        """Log the queued output of failed steps at ERROR, then name cut-short ones.

        The steps still running when the build ended are named at WARNING.
        """
        for entry in self._failed_step_output:
            self.logger.error("%s: failed step output: %s", task_name, entry)
        self._failed_step_output.clear()
        for entry in self._running_steps:
            self.logger.warning(
                "%s: step still running when the build ended: %s", task_name, entry
            )
        self._running_steps.clear()

    def get_summary(self) -> str:
        """Get a summary of the build process."""
        if self.total_steps > 0:
            return (
                f"Docker build completed: {self.current_step}/{self.total_steps} steps"
            )
        else:
            return "Docker build completed"

    def format_progress_bar(self, progress: float, width: int = 20) -> str:
        """Format a simple progress bar."""
        filled = int(width * progress / 100)
        bar = "=" * filled + "-" * (width - filled)
        return f"[{bar}] {progress:.0f}%"

    def log_docker_output(
        self,
        generator,
        task_name: str = "docker command execution",
        log_f=None,
        *,
        failed: bool = False,
    ) -> None:
        """Log the output of a Docker command execution with smart progress tracking.

        This method processes the output from a generator that yields Docker command
        execution results. It logs the output to a specified log file and the logger.
        A step's INFO line carries a progress bar, from ``format_progress_bar``.
        A failed BuildKit step's diagnostics are logged at ERROR just before its
        ``#N ERROR:`` line. A failed cache import's ``#N ERROR:`` line is logged
        at WARNING, without what the import printed. A build that
        ends with no failed step names, at WARNING before Buildx's closing
        ``ERROR:`` line, each step still running. Each call reads the output of
        one build, and keeps none of its steps' output once it returns. A write
        to ``log_f`` that fails is logged at WARNING and ends the writes to it;
        the output is still logged and the closing line follows. The caller
        closes ``log_f``. An item it cannot parse is logged at ERROR and the next
        item is read; an ``error`` item is logged at ERROR. Neither raises.

        Args:
            generator (Generator): A generator that yields Docker command execution results,
                or a list of them, which is left as it was.
            task_name (str, optional): The name of the task being executed. Defaults to "docker command execution".
            log_f (file object, optional): A file object to write log output to. Defaults to None.
            failed: Whether the output is a failed build's, so that the
                closing INFO line reads ``<task> failed.`` rather than
                ``<task> complete.``, before the step summary.
        """
        self._start_build_output()
        try:
            self._log_build_output(generator, task_name, log_f, failed)
        finally:
            self._step_output.clear()
            self._failed_step_output.clear()
            self._running_steps.clear()

    def _log_build_output(
        self, generator, task_name: str, log_f, failed: bool = False
    ) -> None:
        """Log each output item of one build; see ``log_docker_output``."""
        output = None

        def write(text: str) -> None:
            """Write one line to the build log, until a write fails."""
            nonlocal log_f
            if not log_f:
                return
            try:
                log_f.write(text)
            except OSError as e:
                # A build log that cannot be written (a full disk) leaves the
                # console output and the build's outcome as they were; the
                # caller still closes it
                log_f = None
                self.logger.warning(
                    "Could not write the build log of %s: %s", task_name, e
                )

        if isinstance(generator, list):
            # Read a list as a generator is read; the caller's list is kept whole
            generator = iter(generator)

        while True:
            try:
                output = generator.__next__()
                # Handle both dictionary and string output
                if isinstance(output, dict):
                    if "stream" in output:
                        output_str = output["stream"].strip("\r\n").strip("\n")
                        write(f"{task_name}:{output_str}\n")

                        parsed = self.parse_line(output_str)
                        self._log_failed_step_output(task_name)
                        if parsed:
                            message, progress, level = parsed

                            # Log based on parsed level
                            self.log_message_with_level(
                                task_name, message, progress, level
                            )

                    elif "error" in output:
                        write(f"{task_name}:{output['error']}\n")
                        self.logger.error(
                            "Error from %s: %s", task_name, output["error"]
                        )
                else:
                    # Handle raw output (bytes or string)
                    output_str = str(output).strip("\r\n").strip("\n")
                    write(f"{task_name}:{output_str}\n")

                    parsed = self.parse_line(output_str)
                    self._log_failed_step_output(task_name)
                    if parsed:
                        message, progress, level = parsed
                        self.log_message_by_level(task_name, message, level)

            except StopIteration:
                # Get final summary from parser
                summary = self.get_summary()
                self.logger.info(
                    "%s %s. %s", task_name, "failed" if failed else "complete", summary
                )
                break
            except ValueError:
                self.logger.error("Error parsing output from %s: %s", task_name, output)

    def log_message_by_level(self, task_name, message, level):
        """Log a parsed raw-output line at its level, without progress."""
        if level == "ERROR":
            self.logger.error("%s: %s", task_name, message)
        elif level == "WARNING":
            self.logger.warning("%s: %s", task_name, message)
        elif level == "INFO":
            self.logger.info("%s: %s", task_name, message)
        elif level == "DEBUG":
            self.logger.debug("%s: %s", task_name, message)
        elif level == "TRACE" and hasattr(self.logger, "trace"):
            self.logger.trace("%s: %s", task_name, message)

    def log_message_with_level(self, task_name, message, progress, level):
        """Log a parsed stream line at its level; an INFO line shows a progress bar."""
        if level == "ERROR":
            self.logger.error("%s: %s", task_name, message)
        elif level == "WARNING":
            self.logger.warning("%s: %s", task_name, message)
        elif level == "INFO":
            self.logger.info(
                "%s %s: %s", task_name, self.format_progress_bar(progress), message
            )
        elif level == "DEBUG":
            self.logger.debug("%s: %s", task_name, message)
        elif level == "TRACE" and hasattr(self.logger, "trace"):
            self.logger.trace("%s: %s", task_name, message)

    def log_and_raise_build_exception(
        self,
        impl_name: str,
        dockerfile_path: Path,
        image_tag: str,
        e: Exception,
        log_f: Optional[TextIO],
    ):
        """Relay a failed build's output, then raise DockerBuildException.

        The output the build printed is logged at its parsed levels and, when a
        build log is open, written to it, followed by an ``ERROR:`` line that
        names the error. A build log that cannot be written is logged at
        WARNING. The caller closes the build log.

        Args:
            impl_name: The implementation the image is built for.
            dockerfile_path: The Dockerfile the build read.
            image_tag: The tag of the image that failed to build.
            e: The build's error; a ``docker.errors.BuildError`` carries the
                build's output in ``build_log``, another error none.
            log_f: The open build log, or None when none is kept.

        Raises:
            DockerBuildException: Always, chained from ``e``; an output stream
                that breaks during the relay is logged at WARNING first.
        """
        build_log = getattr(e, "build_log", None)
        if build_log is not None:
            try:
                self.log_docker_output(
                    build_log,
                    f"Building Docker image '{image_tag}'",
                    log_f,
                    failed=True,
                )
            except Exception as relay_error:
                # A stream that breaks during the relay (a dropped daemon
                # connection) leaves the build's own error to be raised below
                self.logger.warning(
                    "Could not relay the output of the failed build of '%s': %s",
                    image_tag,
                    relay_error,
                )
        if log_f:
            try:
                log_f.write(f"ERROR: {e}\n")
            except OSError as write_error:
                # The build's own error is raised below all the same
                self.logger.warning(
                    "Could not write the build log of '%s': %s",
                    image_tag,
                    write_error,
                )
        raise DockerBuildException(
            message=f"Failed to build Docker image '{image_tag}': {e}",
            image_name=impl_name,
            dockerfile=str(dockerfile_path),
            build_error=str(e),
        ) from e
