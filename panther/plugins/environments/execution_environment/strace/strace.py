"""Strace execution environment plugin."""

import contextlib
import errno
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from typing import TYPE_CHECKING, Dict, List, Optional, Set, Tuple

from panther.core.command_processor import masked_command_text
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.environments.execution_environment.base_execution_environment import (
    BaseExecutionEnvironment,
)
from panther.plugins.environments.execution_environment.command_generation_utils import (
    create_execution_environment_builder,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (
    _OUTPUT_FORMAT_FLAGS,
    _TIMESTAMP_FLAGS,
    StraceConfig,
    _injected_syscalls,
)
from panther.plugins.services.services_interface import IServiceManager

if TYPE_CHECKING:
    from panther.config.core.models.experiment import TestConfig
    from panther.config.core.models.global_config import GlobalConfig
    from panther.plugins.environments.execution_environment.execution_environment_interface import (
        IExecutionEnvironment,
    )
    from panther.plugins.plugin_manager import PluginManager

# Removes what strace writes before a syscall's name: -f's process id, the
# timestamp_format flag's time (-t, -tt, -ttt or -r), then the instruction
# pointer that -i (passed through additional_parameters) writes in brackets:
# hex digits, or question marks when strace cannot read the pointer.
# Separate -e expressions, not one with ';': the command builder warns on a
# step with more than five ';'.
_STRIP_LINE_PREFIX = (
    "sed -E -e 's/^[0-9]+ +//' -e 's/^ *[0-9][0-9:.]* +//' -e 's/^\\[[0-9a-f?]+] +//'"
)

# The architectures, as a Docker platform names them after its OS part, whose
# images get strace's -k.
_STACK_TRACE_ARCHITECTURES = ("amd64", "x86_64", "386")


def _is_x86_platform(target_platform: Optional[str]) -> bool:
    """Tell whether a Docker platform names an x86 image.

    Args:
        target_platform: The image's platform, such as 'linux/amd64'. None or
            '' is read as 'linux/amd64', as the gdb environment reads it.

    Returns:
        bool: True when the architecture part (the part after the OS, or the
        whole value when it has no '/') is amd64, x86_64 or 386.
    """
    parts = (target_platform or "linux/amd64").lower().split("/")
    architecture = parts[1] if len(parts) > 1 else parts[0]
    return architecture in _STACK_TRACE_ARCHITECTURES


# How long PANTHER lets the building of one missing report take, in seconds.
REPORT_TIMEOUT_SECONDS = 10

# How much of a log is copied between two looks at that limit, in bytes.
_COPY_CHUNK_BYTES = 1024 * 1024

# The service names that the host's shell reads as plain text and that name no
# folder but their own.
_PLAIN_SERVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _summary_commands(service_name: str, named_log: str, log: str, report: str) -> str:
    """Build the shell lines that write a strace log's summary.

    The service's after-run step and PANTHER, on the host, run the same lines.
    They quote none of the values, so none may hold a space or a character the
    shell reads.

    The spacing of the counts follows the tools of the side that writes the
    summary: on macOS it differs from the container's. The date line gives that
    side's time zone: UTC in the containers, the user's own on the host.

    Args:
        service_name: The service, as the summary's title names it.
        named_log: The log's path, as the summary's header gives it.
        log: The path the lines read the log from.
        report: The path the lines write the summary to.

    Returns:
        str: The lines, without a newline at the end.
    """
    return f"""
echo "=== Strace Analysis for {service_name} ===" > {report}
echo "Generated at: $(date)" >> {report}
echo "Strace output file: {named_log}" >> {report}
echo "" >> {report}

# System call counts
echo "=== Top 20 System Calls ===" >> {report}
if [ -f "{log}" ]; then
    {_STRIP_LINE_PREFIX} {log} | grep -oE '^[a-z0-9_]+\\(' | sed 's/($//' | sort | uniq -c | sort -nr | head -20 >> {report} 2>/dev/null || echo "No system calls found" >> {report}
else
    echo "Strace output file not found" >> {report}
fi

echo "" >> {report}

# Network activity analysis
echo "=== Network Activity Summary ===" >> {report}
if [ -f "{log}" ]; then
    echo "Network system calls:" >> {report}
    grep -E '(socket|connect|bind|listen|accept|accept4|send|sendto|sendmsg|recv|recvfrom|recvmsg)\\(' {log} | wc -l >> {report} 2>/dev/null || echo "0" >> {report}

    echo "File I/O operations:" >> {report}
    grep -E '(read|write|open|openat|close)\\(' {log} | wc -l >> {report} 2>/dev/null || echo "0" >> {report}
else
    echo "No network activity data available" >> {report}
fi

echo "" >> {report}

# Error analysis
echo "=== Error Analysis ===" >> {report}
if [ -f "{log}" ]; then
    echo "Common errors found:" >> {report}
    {_STRIP_LINE_PREFIX} {log} | grep -E 'EACCES|ENOENT|EPERM|ECONNREFUSED|ETIMEDOUT|EADDRINUSE' | sed 's/(.*//' | cut -d' ' -f1 | sort | uniq -c | sort -nr >> {report} 2>/dev/null || echo "No errors found" >> {report}
else
    echo "No error data available" >> {report}
fi

echo "" >> {report}

# Performance insights
echo "=== Performance Insights ===" >> {report}
if [ -f "{log}" ]; then
    echo "Process lifecycle:" >> {report}
    grep -E '(execve|fork|clone|exit_group)\\(' {log} | wc -l >> {report} 2>/dev/null || echo "0 lifecycle events" >> {report}

    echo "Signal handling:" >> {report}
    grep -E '(signal|kill|sigaction)\\(' {log} | wc -l >> {report} 2>/dev/null || echo "0 signal events" >> {report}
else
    echo "No performance data available" >> {report}
fi

echo "Analysis complete" >> {report}
""".strip()


def _detailed_commands(service_name: str, log: str, report: str) -> str:
    """Build the shell lines that write a strace log's detailed report.

    As for the summary, both sides run them, and they quote none of the values.
    For a log that holds a NUL byte, what grep writes in place of the lines
    depends on its version, so the two sides' reports, and the summary's counts,
    can differ.

    Args:
        service_name: The service, as the report's title names it.
        log: The path the lines read the log from.
        report: The path the lines write the report to.

    Returns:
        str: The lines, without a newline at the end.
    """
    return f"""
echo "=== Detailed Strace Analysis for {service_name} ===" > {report}
echo "" >> {report}

if [ -f "{log}" ]; then
    echo "=== All Unique System Calls ===" >> {report}
    {_STRIP_LINE_PREFIX} {log} | grep -oE '^[a-z0-9_]+\\(' | sed 's/($//' | sort -u >> {report} 2>/dev/null

    echo "" >> {report}
    echo "=== File Operations ===" >> {report}
    grep -E '(open|openat|creat)\\(' {log} | head -50 >> {report} 2>/dev/null || echo "No file operations found" >> {report}

    echo "" >> {report}
    echo "=== Network Operations ===" >> {report}
    grep -E '(socket|connect|bind|listen|accept4|sendto|sendmsg|recvfrom|recvmsg)\\(' {log} | head -50 >> {report} 2>/dev/null || echo "No network operations found" >> {report}
else
    echo "Strace output file not found for detailed analysis" >> {report}
fi
""".strip()


def _finish_report(commands: str, report: str) -> str:
    """Keep a container's report from its own name until its lines have ended.

    A step that is killed, or whose last write fails, leaves '<report>.tmp'
    only. A write that fails earlier in the lines goes unnoticed.

    Args:
        commands: The lines that write the report to '<report>.tmp'. The last
            one's status tells whether the last write worked.
        report: The report's path in the container.

    Returns:
        str: The lines, then the move into place. No newline follows the move:
        the command builder appends ' || echo ...' to the last line.
    """
    return f"{commands} && mv -f {report}.tmp {report}"


def _is_filled_file(status: os.stat_result) -> bool:
    """Tell whether a file's status is that of a regular file with content."""
    return stat.S_ISREG(status.st_mode) and status.st_size > 0


def _open_trace(log: str) -> Optional[Tuple[int, int]]:
    """Open a strace log for reading, without following a link or waiting.

    The log lies in a folder that the container can write in, so the file is
    judged after it is opened: what takes its place later is not read.

    Args:
        log: The log's path on the host.

    Returns:
        Optional[Tuple[int, int]]: The open file's descriptor, which the caller
        closes, and the size it has. None when there is no trace: a missing or
        empty log, or anything but a regular file. A link counts among these,
        since a container can point it at any file of the host.

    Raises:
        OSError: If the log has content and cannot be read.
    """
    try:
        # Without O_NONBLOCK, a FIFO would wait for its writer; without
        # O_NOCTTY, a terminal could become this process's own.
        descriptor = os.open(
            log, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
        )
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        with contextlib.suppress(FileNotFoundError):
            if _is_filled_file(os.lstat(log)):
                raise
        return None
    status = os.fstat(descriptor)
    if _is_filled_file(status):
        return descriptor, status.st_size
    os.close(descriptor)
    return None


def _copy_trace(descriptor: int, size: int, copy: str, deadline: float) -> None:
    """Copy the start of an open strace log.

    Args:
        descriptor: The open log. A service may still be writing to it.
        size: How many bytes to copy, at most.
        copy: The path to write the copy to.
        deadline: The time.monotonic() value at which to give up.

    Raises:
        OSError: If the log cannot be read or the copy cannot be written.
        subprocess.TimeoutExpired: If the deadline passes before the end.
    """
    left = size
    with open(copy, "wb") as target:
        while left > 0:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired("copy", REPORT_TIMEOUT_SECONDS)
            chunk = os.read(descriptor, min(left, _COPY_CHUNK_BYTES))
            if not chunk:
                break
            target.write(chunk)
            left -= len(chunk)


def _run_report_commands(commands: str, folder: str, deadline: float) -> None:
    """Run a report's lines in bash on the host, their output discarded.

    A program that fails inside the lines goes unnoticed unless it is the last,
    as in the container.

    Args:
        commands: The lines to run.
        folder: The folder to run them in.
        deadline: The time.monotonic() value at which to give up.

    Raises:
        OSError: If bash cannot be started.
        subprocess.CalledProcessError: If bash ends with another status than 0.
        subprocess.TimeoutExpired: If bash still runs at the deadline.
    """
    # Nothing else of the user's environment: BASH_ENV, an exported function or
    # GREP_OPTIONS would change what the lines write. The locale is the
    # containers', for the sort order and the date's form.
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "TMPDIR": os.path.abspath(folder),
    }
    if "TZ" in os.environ:
        environment["TZ"] = os.environ["TZ"]
    process = subprocess.Popen(
        ["bash", "-c", commands],
        cwd=folder,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        status = process.wait(timeout=max(0.0, deadline - time.monotonic()))
    except BaseException:
        # Without the group, only bash would end: the programs it started
        # would read a long log to its end.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.kill()
        process.wait()
        raise
    if status != 0:
        raise subprocess.CalledProcessError(status, "bash")


@register_plugin(
    plugin_type=PluginType.EXECUTION_ENVIRONMENT,
    name="strace",
    version="1.0.0",
    description="System call tracing execution environment",
    author="PANTHER Team",
    capabilities=["syscall_tracing", "performance_analysis", "debugging"],
    external_dependencies=["strace>=4.0"],
    runtime_mode="debug",
)
class StraceEnvironment(BaseExecutionEnvironment):
    """System call tracing execution environment using strace.

    Wraps service execution with strace to capture system calls, network
    operations, file I/O, and timing data. Supports full syscall tracing
    or network-focused subsets, child process following, and automated
    post-processing with statistical analysis.

    The service's after-run step writes the reports. A test often ends while
    the service still runs, and its container is then killed before that step,
    so a report that is missing when the outputs are collected, or at teardown,
    is built on the host from the strace log.

    Configuration via ``StraceConfig``:
        - ``strace_binary``: Path to strace executable.
        - ``trace_all_syscalls`` / ``trace_network_syscalls``: Tracing scope.
        - ``excluded_syscalls``: Syscalls to exclude.
        - ``output_format``: strace's -v (verbose) or -e raw=all (raw).
        - ``include_kernel_stack`` / ``stack_traces``: strace's -k, for an
          x86 image only.
        - ``timeout``: Run strace under ``timeout N`` when set above 0.
        - ``generate_detailed_analysis``: Add the detailed report
          (``strace_detailed``); the summary is always written.

    Output files:
        - ``strace_log``: Raw syscall trace with arguments and return values.
        - ``strace_summary``: Top syscalls, network activity, error analysis.
        - ``strace_detailed``: Extended analysis (optional).

    Attributes:
        target_platform: The image's Docker platform, such as 'linux/amd64',
            which decides whether -k is passed. None is read as linux/amd64.
    """

    def __init__(
        self,
        env_config_to_test: StraceConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ):
        """Initialize the strace environment."""
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )

        self.target_platform = target_platform
        # The reports the host could not build: each is tried once.
        self._unbuilt_reports: Set[str] = set()

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get strace-specific output patterns.

        Returns:
            List of (output_type, filename_pattern) tuples
        """
        return [
            ("strace_log", "strace_{service_name}.log"),
            ("strace_summary", "strace_summary_{service_name}.txt"),
            ("syscall_stats", "strace_stats_{service_name}.log"),
            ("timing", "strace_timing_{service_name}.log"),
        ]

    def get_additional_output_discovery_patterns(self) -> Dict[str, List[str]]:
        """Get additional strace discovery patterns.

        Returns:
            Dict mapping output types to lists of glob patterns
        """
        return {
            "strace_child": ["strace_*_child_*.log"],
            "strace_error": ["*strace*.err", "*strace*error*"],
            "strace_filtered": ["strace_filtered_*.log"],
        }

    def collect_outputs(self) -> Dict[str, str]:
        """Collect the outputs, after building the reports that are missing.

        A report built while its service still runs describes the log as it
        stood then; it is not built again at teardown.

        Returns:
            Dict[str, str]: Each output's key and its path on the host.
        """
        self._build_missing_reports()
        return super().collect_outputs()

    def teardown_environment(self) -> None:
        """Tear down, then build the reports that are still missing.

        The outputs of a test that raised are never collected. The network
        environment, torn down first, has ended the containers by now.
        """
        super().teardown_environment()
        self._build_missing_reports()

    def _build_missing_reports(self) -> None:
        """Build on the host each registered report that has a log but no file.

        A report that cannot be built is left out with one WARNING, which names
        the kind of error only: the error's own text could be read in the
        test's log as the test's own failure or time-out.
        """
        for info in list(self.output_files.values()):
            report_type, service_name = info["type"], info["service"]
            if report_type not in ("strace_summary", "strace_detailed"):
                continue
            log_info = self.output_files.get(f"strace_log_{service_name}")
            if log_info is None or info["path"] in self._unbuilt_reports:
                continue
            if not _PLAIN_SERVICE_NAME.fullmatch(service_name):
                self.logger.debug(
                    "No %s is built on the host for service %r: its name is not "
                    "plain text to a shell",
                    report_type,
                    service_name,
                )
                continue
            report = self._resolve_container_path_to_host(info["path"], service_name)
            log = self._resolve_container_path_to_host(log_info["path"], service_name)
            try:
                if not os.path.exists(report):
                    self._build_report(
                        report_type, service_name, log_info["path"], log, report
                    )
            except (OSError, subprocess.SubprocessError) as error:
                self._unbuilt_reports.add(info["path"])
                self.logger.warning(
                    "The %s report %s was not built from the strace log %s, which "
                    "is kept (%s)",
                    report_type,
                    report,
                    log,
                    type(error).__name__,
                )

    def _build_report(
        self, report_type: str, service_name: str, named_log: str, log: str, report: str
    ) -> None:
        """Build one report on the host, if its log holds a trace.

        The lines read a copy of the log: the container cannot change it, and it
        ends where the log ended when it was opened. The copy and the lines share
        REPORT_TIMEOUT_SECONDS.

        Args:
            report_type: 'strace_summary' or 'strace_detailed'.
            service_name: The traced service.
            named_log: The log's path in the container.
            log: The log's path on the host.
            report: The report's path on the host.

        Raises:
            OSError: If the log cannot be read or is larger than half of the
                free disk, the copy or the report cannot be written, or bash
                cannot be started.
            subprocess.SubprocessError: If bash fails, or the time runs out.
        """
        deadline = time.monotonic() + REPORT_TIMEOUT_SECONDS
        trace = _open_trace(log)
        if trace is None:
            return
        descriptor, size = trace
        try:
            # The services and PANTHER's own log still write to this disk.
            if size > shutil.disk_usage(self.output_dir).free // 2:
                raise OSError(errno.ENOSPC, "No room for a copy of the strace log")
            with tempfile.TemporaryDirectory(
                prefix=".", dir=self.output_dir, ignore_cleanup_errors=True
            ) as folder:
                _copy_trace(descriptor, size, os.path.join(folder, "log"), deadline)
                # Names in the working folder: the output folder's own path may
                # hold a space, which the lines do not quote.
                if report_type == "strace_summary":
                    commands = _summary_commands(
                        service_name, named_log, "log", "report"
                    )
                else:
                    commands = _detailed_commands(service_name, "log", "report")
                _run_report_commands(commands, folder, deadline)
                # A report the after-run step has finished meanwhile stays. One
                # that it finishes between this look and the move is replaced.
                if not os.path.exists(report):
                    os.replace(os.path.join(folder, "report"), report)
                    self.logger.debug("Built %s on the host: %s", report_type, report)
        finally:
            os.close(descriptor)

    def _setup_plugin_specific_environment(
        self, services_managers: List[IServiceManager], timestamp: str
    ):
        """Set up strace tracing for all services using shared utilities.

        Args:
            services_managers: List of service managers to potentially modify
            timestamp: Timestamp for this execution (used for file naming)
        """
        self.logger.info(
            f"Setting up strace environment for {len(services_managers)} services"
        )
        self.logger.debug(
            f"Services to configure: {[getattr(s, 'service_name', s.__class__.__name__) for s in services_managers]}"
        )

        for service in services_managers:
            service_name = getattr(service, "service_name", service.__class__.__name__)

            # Create command builder using shared utilities
            command_builder = create_execution_environment_builder(
                service=service,
                environment_name="strace",
                timestamp=timestamp,
                register_output_callback=self.register_output_file,
                logger=self.logger,
            )

            # Register output files and get their paths
            strace_output_file = command_builder.register_output_file(
                file_type="strace_log",
                extension="log",
                description="System call trace log",
            )

            strace_summary_file = command_builder.register_output_file(
                file_type="strace_summary",
                extension="txt",
                description="Strace analysis summary",
            )

            self.logger.debug(f"Registered strace output files for {service_name}:")
            self.logger.debug(f"  Log file: {strace_output_file}")
            self.logger.debug(f"  Summary file: {strace_summary_file}")

            main_wrapper = self.to_command(output_file=strace_output_file)
            # The user's additional_parameters may hold a secret, as in -E NAME=value
            shown_wrapper = (
                masked_command_text(main_wrapper)
                if self.logger.isEnabledFor(logging.DEBUG)
                else ""
            )
            self.logger.debug(
                f"Built strace command for {service_name}: {shown_wrapper}"
            )

            setup_commands = self._strace_setup_commands(
                strace_output_file, service_name
            )

            self.logger.debug(
                f"Setup commands for {service_name}: {len(setup_commands)} commands"
            )
            self.logger.debug(f"Main wrapper for {service_name}: {shown_wrapper}")

            # Add the strace wrapper using new architecture
            self.logger.debug(f"Adding strace wrapper command for {service_name}")
            command_builder.add_wrapper_command(
                description=f"Setup strace wrapper for {command_builder.service_name}\n",
                is_critical=False,
                setup_commands=setup_commands,
                main_command_wrapper=main_wrapper,
            )
            self.logger.debug(f"Wrapper command added successfully for {service_name}")

            # Add comprehensive post-processing for strace analysis
            self._add_strace_analysis_commands(
                command_builder, strace_output_file, strace_summary_file
            )

            # Build and apply all commands to the service
            self.logger.debug(f"About to build and apply commands for {service_name}")
            results = command_builder.build_and_apply(self.modify_service_commands)
            shown = (
                masked_command_text(results)
                if self.logger.isEnabledFor(logging.DEBUG)
                else ""
            )
            self.logger.debug(f"build_and_apply returned for {service_name}: {shown}")

            self.logger.info(
                "Successfully configured strace for service %s",
                command_builder.service_name,
            )
            self.logger.debug("Applied modifications: %s", shown)

            # Debug: Check if modification callback was actually called
            self.logger.debug(
                f"Strace configuration completed for {service_name}. Callback results: {shown}"
            )

    def _build_strace_command(self, output_file: str) -> str:
        """Build the strace command with configured options.

        Args:
            output_file: Path to write strace output

        Returns:
            str: Complete strace command
        """
        # Get strace binary
        strace_binary = self._get_config_value("strace_binary", "strace")

        command_parts = [strace_binary]  # "sudo",

        # Add output file
        command_parts.extend(["-o", output_file])

        # A stack trace after each syscall: either field asks for it, and the
        # image's platform, not the machine PANTHER runs on, decides.
        stack_traces = self._get_config_value(
            "include_kernel_stack"
        ) or self._get_config_value("stack_traces")
        if stack_traces and _is_x86_platform(self.target_platform):
            command_parts.append("-k")

        command_parts.extend(
            _OUTPUT_FORMAT_FLAGS[self._get_config_value("output_format", "normal")]
        )

        timestamp_flag = _TIMESTAMP_FLAGS[self._get_config_value("timestamp_format")]
        if timestamp_flag:
            command_parts.append(timestamp_flag)
        if self._get_config_value("decode_fds"):
            command_parts.append("-yy")
        if self._get_config_value("trace_children"):
            command_parts.append("-f")
        string_limit = self._get_config_value("string_limit")
        if string_limit is not None:
            command_parts.extend(["-s", str(string_limit)])
        # Exclude specified syscalls
        excluded_syscalls = self._get_config_value("excluded_syscalls")

        inject_errors = self._get_config_value("inject_errors")

        # Trace only the selected syscall classes unless all are traced
        trace_all_syscalls = self._get_config_value("trace_all_syscalls")
        if trace_all_syscalls:
            # One trace= qualifier: every syscall but the excluded ones. An
            # empty name names no syscall, so it is left out of the list.
            excluded = ",".join(name for name in excluded_syscalls or [] if name)
            command_parts.extend(
                ["-e", f"trace=!{excluded}" if excluded else "trace=all"]
            )
        elif excluded_syscalls:
            # No class is selected here: StraceConfig refuses an exclusion
            # beside one.
            excluded = ",".join(excluded_syscalls)
            command_parts.extend(["-e", f"trace=!{excluded}"])
        else:
            traced = []
            trace_network_syscalls = self._get_config_value("trace_network_syscalls")
            if trace_network_syscalls:
                traced.extend(
                    "network,read,write,send,recv,connect,bind,listen,accept".split(",")
                )
            if self._get_config_value("trace_file_syscalls"):
                traced.append("file")
            if traced:
                # strace injects only into syscalls it traces. Without a class
                # every syscall is traced, and a name here would narrow that.
                for name in _injected_syscalls(inject_errors):
                    if name not in traced:
                        traced.append(name)
                command_parts.extend(["-e", f"trace={','.join(traced)}"])

        if inject_errors:
            command_parts.extend(["-e", f"inject={inject_errors}"])

        strace_cmd = " ".join(command_parts)

        # Add any additional parameters
        additional_parameters = self._get_config_value("additional_parameters")
        if additional_parameters:
            additional = " ".join(additional_parameters)
            strace_cmd = f"{strace_cmd} {additional}"

        # None and 0 leave strace to the run's own timeout.
        timeout = self._get_config_value("timeout")
        if timeout:
            strace_cmd = f"timeout {timeout} {strace_cmd}"

        return strace_cmd

    def _strace_setup_commands(self, output_file: str, service_name: str) -> List[str]:
        """Build the setup commands that run before the wrapped service.

        Args:
            output_file: Path to write strace output
            service_name: Name of the service for logging

        Returns:
            List[str]: The output file creation and the strace availability check,
            whose log names the configured strace binary.
        """
        # Create directory for output file to ensure it can be written
        output_dir = "/".join(output_file.split("/")[:-1])
        setup_commands = [f"mkdir -p {output_dir}; touch {output_file};"]

        # Add strace availability check. The binary and the service name are
        # shell-quoted, so a path holding a space is read as one word. The
        # listing names the path itself ('-d'), never a folder's contents, and
        # '--' keeps a path that starts with '-' from being read as options,
        # by `command -v` as by ls: without it, '-v' or '--' leaves `command`
        # no name to look up, and it reports the binary as found.
        strace_binary = self._get_config_value("strace_binary", "strace")
        binary = shlex.quote(strace_binary)
        setup_log = shlex.quote(f"/app/logs/{service_name}_strace_exec_env_setup.log")
        setup_err_log = shlex.quote(
            f"/app/logs/{service_name}_strace_exec_env_setup.log.err"
        )
        not_found = shlex.quote(f"ERROR: strace not found at {strace_binary}")
        no_file = shlex.quote(f"No file at {strace_binary}")
        found = shlex.quote(f"strace found at: {strace_binary}")
        availability_check = f"""
# Check if strace is available
touch {setup_log}
touch {setup_err_log}
if ! command -v -- {binary} >/dev/null 2>&1; then
    echo {not_found} >> {setup_log}
    ls -ld -- {binary} >> {setup_log} 2>&1 || echo {no_file} >> {setup_log}
    echo "strace on PATH: $(command -v strace || echo none)" >> {setup_log}
    dpkg -l | grep strace >> {setup_log} 2>&1 || echo 'strace package not installed' >> {setup_log}
else
    echo {found} >> {setup_log}
    {binary} --version >> {setup_log} 2>&1 || echo 'strace version check failed' >> {setup_log}
fi"""

        setup_commands.append(availability_check)

        return setup_commands

    def _add_strace_analysis_commands(
        self, command_builder, strace_output_file: str, summary_file: str
    ):
        """Add comprehensive strace analysis post-processing commands.

        Each step writes beside its report and moves it into place at the end,
        so a step that is killed, or whose last write fails, leaves no report
        under the report's name.

        Args:
            command_builder: The command builder to add commands to
            strace_output_file: Path to the strace output file
            summary_file: Path to the summary file to generate
        """
        service_name = command_builder.service_name

        command_builder.add_post_processing(
            input_file=strace_output_file,
            output_file=summary_file,
            processing_command=_finish_report(
                _summary_commands(
                    service_name,
                    strace_output_file,
                    strace_output_file,
                    f"{summary_file}.tmp",
                ),
                summary_file,
            ),
            description="strace analysis and summary generation",
            file_type="strace_summary",
        )

        # Add optional detailed analysis if configured
        generate_detailed_analysis = self._get_config_value(
            "generate_detailed_analysis"
        )

        if generate_detailed_analysis:
            detailed_file = command_builder.register_output_file(
                file_type="strace_detailed",
                extension="detailed.txt",
                description="Detailed strace analysis",
            )

            command_builder.add_post_processing(
                input_file=strace_output_file,
                output_file=detailed_file,
                processing_command=_finish_report(
                    _detailed_commands(
                        service_name, strace_output_file, f"{detailed_file}.tmp"
                    ),
                    detailed_file,
                ),
                description="detailed strace analysis",
                file_type="strace_detailed",
            )

    def to_command(self, output_file: str) -> str:
        """Generate the strace wrapper prefix for the service's command.

        The builder appends ' "$@"'.

        Args:
            output_file: Path strace writes its log to: the service's
                registered strace_log path.

        Returns:
            str: The strace invocation, ending in the -- that separates strace's
            options from the command it traces
        """
        return f"{self._build_strace_command(output_file)} --"

    def update_environment(
        self,
        execution_environment: List["IExecutionEnvironment"],
        global_config: "GlobalConfig",
        plugin_manager: Optional["PluginManager"],
        services_managers: List[IServiceManager],
        test_config: "TestConfig",
    ) -> None:
        """Update environment for strace execution.

        This method is called to update the environment configuration
        for strace-specific requirements.

        Args:
            execution_environment: Current execution environment
            global_config: Global configuration
            plugin_manager: Plugin manager instance
            services_managers: List of service managers
            test_config: Test configuration
        """
        # Add any strace-specific environment updates here
        # For now, this is a no-op as strace doesn't require
        # special environment modifications
        self.logger.debug("Updated environment for strace execution")
        pass
