"""Strace system call tracer configuration schema."""

import re
from typing import Any, Dict, List, Optional

from pydantic import Field, field_validator, model_validator

from panther.config.core.components.field_coercion import validate_integer_field
from panther.config.core.models.environment import (
    ExecutionEnvironmentConfig,
    base_output_format_counts_as_unset,
)

# strace's flag for each StraceConfig.timestamp_format; 'none' adds no flag.
_TIMESTAMP_FLAGS: Dict[str, Optional[str]] = {
    "none": None,
    "time": "-t",
    "relative": "-r",
    "unix": "-ttt",
    "us": "-tt",
}

# strace's flags for each StraceConfig.output_format; 'normal' adds none.
_OUTPUT_FORMAT_FLAGS: Dict[str, List[str]] = {
    "normal": [],
    "raw": ["-e", "raw=all"],
    "verbose": ["-v"],
}

# A syscall written by its name, with an optional leading '?'. A class
# (%network), a regex (/^send), a number or a name@64 does not match.
_PLAIN_SYSCALL_NAME = re.compile(r"\??[A-Za-z][A-Za-z0-9_]*")


def _injected_syscalls(inject_errors: Optional[str]) -> List[str]:
    """Return the plain syscall names an inject_errors value injects into.

    The injected set is the text before the first ':', split on commas.

    Args:
        inject_errors: The configured value; None and '' both mean unset.

    Returns:
        List[str]: Each plain name as it is written, a leading '?' included,
        in order. The set's other items ('all', 'none', a class, a regex, a
        number, a name@64, a name starting with '_') are left out.
    """
    injected_set = (inject_errors or "").split(":", 1)[0]
    names = [name.strip() for name in injected_set.split(",")]
    return [
        name
        for name in names
        if _PLAIN_SYSCALL_NAME.fullmatch(name)
        and name.removeprefix("?") not in ("all", "none")
    ]


def _is_negative_number(value) -> bool:
    """Tell whether a numeric string or float is below 0, before the conversion.

    A string is read as the conversion (validate_integer_field) reads it: once
    its surrounding whitespace is dropped, one holding an underscore or a
    character outside ASCII, such as other scripts' digits, is not read here,
    so the conversion refuses its spelling by name.

    Args:
        value: A configured value of any type.

    Returns:
        bool: True for a float, or a string of ASCII characters without an
            underscore, that reads as a number below 0.
    """
    if isinstance(value, str):
        if not value.strip().isascii() or "_" in value:
            return False
    elif not isinstance(value, float):
        return False
    try:
        return float(value) < 0
    except ValueError:
        return False


class StraceConfig(ExecutionEnvironmentConfig):
    """Strace configuration for system call tracing.

    Strace traces system calls and signals made by a process, recording
    each syscall's name, arguments, and return value. Use when diagnosing
    I/O issues, analyzing network behavior at the syscall level, or
    understanding how a service interacts with the kernel.

    Particularly useful for protocol testing: with ``trace_all_syscalls``
    false, the ``trace_network_syscalls`` option filters output to
    network-relevant syscalls (connect, send, recv, socket, etc.), making it
    easier to trace protocol handshakes and data transfer at the OS level.

    Related execution environments:
        - GDB: Interactive debugging with stack traces (complementary).
        - GPerf CPU: Statistical CPU profiling (higher level than strace).
        - Memcheck: Memory error detection (application level, not syscall).

    Inherited fields from ``ExecutionEnvironmentConfig``:
        - ``enabled``: false leaves this entry out of its test at load (default: True).

    Example YAML::

        execution_environment:
          - type: strace
            trace_all_syscalls: false
            trace_network_syscalls: true
            trace_children: true
            timestamp_format: relative
    """

    # -- Binary and process configuration --

    strace_binary: str = Field(
        default="/usr/bin/strace",
        description=(
            "Absolute path to the strace binary. Override if strace "
            "is installed in a non-standard location. "
            "Default: '/usr/bin/strace'."
        ),
    )
    excluded_syscalls: List[str] = Field(
        default_factory=lambda: [],
        description=(
            "List of syscall names to exclude from tracing. Use to "
            "reduce noise from high-frequency, uninteresting calls. "
            "Refused when trace_all_syscalls is False and "
            "trace_network_syscalls or trace_file_syscalls is set: strace "
            "cannot subtract syscalls from a class. "
            "Example: ['clock_gettime', 'gettimeofday']. "
            "Default: [] (no exclusion)."
        ),
    )
    include_kernel_stack: bool = Field(
        default=True,
        description=(
            "Print a stack trace after each syscall (strace's -k, which "
            "requires strace >= 4.9). Despite the name, the frames are the "
            "traced program's user-space frames, not kernel frames. -k is "
            "passed when this field or stack_traces is set, and only for an "
            "x86 image (platform amd64, x86_64 or 386; without a platform "
            "the image is read as linux/amd64). Default: True."
        ),
    )
    trace_all_syscalls: bool = Field(
        default=True,
        description=(
            "Trace all syscalls, including those not typically "
            "monitored. When False, only selected categories are "
            "traced. Default: True."
        ),
    )
    trace_network_syscalls: bool = Field(
        default=False,
        description=(
            "Add the network-related syscalls (strace's network class "
            "plus read, write, send, recv, connect, bind, listen, "
            "accept) to the traced set. Only read when "
            "trace_all_syscalls is False. Default: False."
        ),
    )
    timeout: Optional[int] = Field(
        default=None,
        description=(
            "Time limit in seconds for strace: the wrapper runs "
            "`timeout N <strace command>`, so `timeout` signals strace once "
            "N seconds have passed. None or 0 adds no `timeout`, and the "
            "run's own timeout ends the service. Must be 0 or more; a "
            "boolean is refused. Default: None."
        ),
    )
    additional_parameters: List[str] = Field(
        default_factory=list,
        description=(
            "Additional command-line parameters passed verbatim to "
            "strace. Example: ['-e', 'trace=memory']. "
            "Default: [] (empty)."
        ),
    )

    # -- Output format and detail options --

    output_format: str = Field(
        default="normal",
        description=(
            "How strace prints each syscall's arguments. Options: 'normal' "
            "(strace's own abbreviated decoding, no flag), 'raw' (every "
            "argument undecoded, in hex: strace's -e raw=all, which also "
            "drops the file names decode_fds adds), 'verbose' (every "
            "structure unabbreviated, including each started program's "
            "whole environment, values cut at the string limit: strace's "
            "-v). "
            "Default: 'normal'."
        ),
    )
    decode_fds: bool = Field(
        default=True,
        description=(
            "Decode file descriptor numbers to show associated file "
            "names, socket addresses, or pipe endpoints where "
            "possible (strace's -yy). Default: True."
        ),
    )
    timestamp_format: str = Field(
        default="us",
        description=(
            "Timestamp prefixed to each syscall line. Options: 'none' "
            "(no timestamps), 'time' (wall-clock HH:MM:SS, strace's -t), "
            "'relative' (seconds since the previous syscall, -r), "
            "'unix' (epoch seconds with microseconds, -ttt), 'us' "
            "(wall-clock with microseconds, -tt). Default: 'us'."
        ),
    )

    # -- Performance and filtering options --

    trace_children: bool = Field(
        default=True,
        description=(
            "Follow fork(), vfork(), and clone() calls to trace "
            "child processes (strace's -f). Essential for services "
            "that spawn worker processes. Default: True."
        ),
    )
    trace_file_syscalls: bool = Field(
        default=False,
        description=(
            "Include syscalls that take a file name (open, openat, stat, "
            "unlink, etc.) in trace output: adds strace's 'file' class to "
            "the traced set. Only read when trace_all_syscalls is False. "
            "Default: False."
        ),
    )

    # -- Advanced options --

    string_limit: Optional[int] = Field(
        default=None,
        description=(
            "Maximum number of characters printed for string "
            "arguments (strace's -s N); must be 0 or more. None passes "
            "no -s, which leaves strace's own default of 32. Default: None."
        ),
    )
    stack_traces: bool = Field(
        default=False,
        description=(
            "Print a user-space stack trace after each syscall: the same "
            "strace -k that include_kernel_stack passes, so either field "
            "set passes it, and only for an x86 image. Requires strace "
            ">= 4.9 compiled with libunwind support. Default: False."
        ),
    )
    inject_errors: Optional[str] = Field(
        default=None,
        description=(
            "Inject errors into syscalls for fault-injection testing, "
            "passed to strace as -e inject=<spec> (needs strace 4.16 "
            "or later). Format: 'syscall:error=ERRNO:when=SPEC'. "
            "Example: 'connect:error=ECONNREFUSED:when=1'. "
            "strace injects only into syscalls it traces, so when "
            "trace_network_syscalls or trace_file_syscalls selects the "
            "traced set, each plain syscall name given here is traced too. "
            "A set that starts with '!' is refused, and so is a plain name "
            "that excluded_syscalls also lists. Only plain names (letters, "
            "digits and underscores, starting with a letter) are added and "
            "checked: a class (%network), a regex (/^send), 'all', 'none', a "
            "number or a name@64 is only passed to strace as written. "
            "Default: None (no injection)."
        ),
    )

    # -- Post-run analysis --

    generate_detailed_analysis: bool = Field(
        default=False,
        description=(
            "Add a post-run step that writes the detailed strace report "
            "(output type strace_detailed, "
            "`<service>_strace_detailed_<timestamp>.detailed.txt`): every "
            "distinct syscall name, then up to 50 file-operation lines and "
            "50 network-operation lines from the strace log. The summary is "
            "written either way. Default: False."
        ),
    )

    # -- Environment-specific fields --

    type: str = Field(default="strace", description="Execution environment type")

    # -- Override: strace uses a higher failure threshold than the base default --

    failure_threshold_count: int = Field(
        default=3,
        description=(
            "Number of consecutive health-check failures before the "
            "service is marked unhealthy. Default: 3 (overrides base default of 1)."
        ),
    )

    @model_validator(mode="after")
    def validate_traced_and_injected_syscalls(self) -> "StraceConfig":
        """Refuse an exclusion or an injection the traced set cannot honour.

        Returns:
            The configuration, unchanged.

        Raises:
            ValueError: excluded_syscalls is set beside a syscall class while
                trace_all_syscalls is false, inject_errors names a negated
                set, or inject_errors names a syscall that excluded_syscalls
                also lists.
        """
        # Each message names its fields: a model validator's error has no
        # field location.
        if self.excluded_syscalls and not self.trace_all_syscalls:
            classes = [
                name
                for name in ("trace_network_syscalls", "trace_file_syscalls")
                if getattr(self, name)
            ]
            if classes:
                raise ValueError(
                    f"excluded_syscalls cannot be combined with "
                    f"{' and '.join(classes)} when trace_all_syscalls is false: "
                    f"strace cannot subtract syscalls from a class"
                )
        if (self.inject_errors or "").startswith("!"):
            raise ValueError(
                f"inject_errors must not start with '!', as "
                f"{self.inject_errors!r} does: name the syscalls to inject into"
            )
        excluded = {name.removeprefix("?") for name in self.excluded_syscalls}
        untraced = [
            name
            for name in _injected_syscalls(self.inject_errors)
            if name.removeprefix("?") in excluded
        ]
        if untraced:
            raise ValueError(
                f"inject_errors names {', '.join(untraced)}, which "
                f"excluded_syscalls leaves out of the trace: strace injects only "
                f"into syscalls it traces"
            )
        return self

    @field_validator("timestamp_format")
    @classmethod
    def validate_timestamp_format(cls, v):
        """Validate the timestamp format."""
        if v not in _TIMESTAMP_FLAGS:
            raise ValueError(
                f"Timestamp format must be one of {list(_TIMESTAMP_FLAGS)}"
            )
        return v

    @field_validator("output_format", mode="before")
    @classmethod
    def saved_output_format(cls, v):
        """Count the old saved default as not set."""
        return base_output_format_counts_as_unset(cls, v)

    @field_validator("output_format")
    @classmethod
    def validate_output_format(cls, v: str) -> str:
        """Refuse an output format strace has no flag for.

        Args:
            v: The configured output format.

        Returns:
            The output format, unchanged.

        Raises:
            ValueError: If the value is not 'normal', 'raw' or 'verbose'.
        """
        if v not in _OUTPUT_FORMAT_FLAGS:
            raise ValueError(
                f"output_format must be one of {list(_OUTPUT_FORMAT_FLAGS)}, "
                f"not {v!r}"
            )
        return v

    # Universal validators for flexible type conversion
    @field_validator("timeout", mode="before")
    @classmethod
    def validate_timeout(cls, v: Any) -> Optional[int]:
        """Convert string/float to integer for the optional timeout.

        Args:
            v: The configured value: None, an integer, or a numeric string or
                float.

        Returns:
            None, or the value as an integer of 0 or more.

        Raises:
            ValueError: If the value is below 0, or is refused by the shared
                validate_integer_field: a boolean (with its 'must be a
                number' message), a float or decimal string that is not a
                whole number, or a value of another type.
        """
        if v is None:
            return v
        if _is_negative_number(v):
            # Checked before the conversion, so a negative value such as
            # '-0.5' gets this message.
            raise ValueError(f"timeout must be 0 or more seconds or None, not {v!r}")
        seconds = validate_integer_field(v, "timeout")
        if seconds < 0:
            raise ValueError(f"timeout must be 0 or more seconds or None, not {v!r}")
        return seconds

    @field_validator("string_limit", mode="before")
    @classmethod
    def validate_string_limit(cls, v: Any) -> Optional[int]:
        """Convert string/float to integer for optional string limit.

        Args:
            v: The configured value: None, an integer, or a numeric string or float.

        Returns:
            None, or the value as a non-negative integer.

        Raises:
            ValueError: If the value is a boolean, is below 0, is a float
                that is not a whole number (inf and nan included), is a
                string that, once its surrounding whitespace is dropped, is
                not a plain ASCII integer or decimal number (one holding an
                underscore or a non-ASCII digit, "1e3" without a dot and
                "abc.d" included), is a plain integer string longer than 4300
                digits (int()'s limit from Python 3.10.7; 3.10.0 to 3.10.6
                have none), is a decimal string with a fractional part
                ("64.7") or too large for a float ("1.0e999"), or is of
                another type. A string with a dot is read exactly as a
                decimal number (the shared validate_integer_field): "64.0"
                and "1.5e3", in scientific notation, load as 64 and 1500 with
                a warning.
        """
        if v is None:
            return v
        if isinstance(v, bool) or _is_negative_number(v):
            # Checked before the conversion, so a negative value such as
            # '-0.5' gets this message.
            raise ValueError(
                f"string_limit must be a non-negative integer or None, not {v!r}"
            )
        limit = validate_integer_field(v, "string_limit")
        if limit < 0:
            raise ValueError(
                f"string_limit must be a non-negative integer or None, not {v!r}"
            )
        return limit
