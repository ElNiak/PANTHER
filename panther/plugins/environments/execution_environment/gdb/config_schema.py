"""GDB execution environment configuration schema."""

import string
from typing import Any, List, Optional

from pydantic import Field, ValidationInfo, field_validator

from panther.config.core.components.field_coercion import validate_integer_field
from panther.config.core.models.environment import (
    ExecutionEnvironmentConfig,
    base_output_format_counts_as_unset,
)

# The line that ends the here-document gdb's set-up writes the script through.
_HERE_DOCUMENT_END = "EOF"


class GdbConfig(ExecutionEnvironmentConfig):
    """GDB debugging configuration for automated crash analysis.

    Wraps GDB (GNU Debugger) to provide systematic, automated debugging of
    C/C++ services: automatic stack traces on crashes, core dump collection,
    debug-symbol compilation flags, and optional AddressSanitizer integration.
    Use when investigating crashes, segfaults, or assertion failures in native
    protocol implementations (e.g., Picoquic, LSQUIC).

    GDB focuses on *crash debugging and post-mortem analysis*, whereas
    Valgrind tools (Memcheck, Helgrind) detect runtime errors during
    execution. GDB can run alongside sanitizers (ASan) for combined coverage.

    Related execution environments:
        - Memcheck: Memory error detection without recompilation (slower).
        - Helgrind: Thread safety analysis (also requires no recompilation).
        - Strace: Syscall-level tracing (no debugging symbols needed).
        - GPerf CPU: CPU profiling (performance, not correctness).

    Inherited fields from ``ExecutionEnvironmentConfig``:
        - ``enabled``: false leaves this entry out of its test at load (default: True).

    Example YAML::

        execution_environment:
          - type: gdb
            auto_backtrace: true
            backtrace_full: true
            enable_core_dumps: true
            debug_symbols: true
            optimization_level: O0
            enable_asan: false
            output_format: detailed
    """

    # Plugin type identifier -- do not change.
    type: str = Field(default="gdb", description="Execution environment type")

    # -- GDB binary configuration --

    gdb_binary: str = Field(
        default="/usr/bin/gdb",
        description=(
            "Absolute path to the GDB binary. Override if GDB is "
            "installed in a non-standard location. "
            "Default: '/usr/bin/gdb'."
        ),
    )

    # -- Debugging options --

    enable_core_dumps: bool = Field(
        default=True,
        description=(
            "Enable core dump generation so crashes can be analyzed "
            "post-mortem with 'gdb <binary> <core>': sets CORE_DUMP_FILE "
            "in the debugged program's environment, and GDB writes a "
            "core file only when both this and save_core_dump are True. "
            "When False, GDB writes no core file and none is registered, "
            "whatever save_core_dump says, and the setup sets the core-size "
            "limit (soft and hard) to 0, which GDB, the service and every "
            "program the entrypoint starts afterwards inherit, another "
            "execution environment's wrapper included. When True, the setup "
            "tries to lift the core-size limit; when it cannot (a finite hard "
            "limit without CAP_SYS_RESOURCE), it logs that to the setup log and "
            "raises the soft limit to the hard one; "
            "under Docker Compose the container's limit is already unlimited. "
            "With True, gdb's setup, when it wraps at least one service, "
            "also tries to lift PANTHER's own process core-size limit in the "
            "same way: soft and hard, or only the soft one up to a hard limit "
            "it cannot raise. The test's teardown, also after Ctrl-C, puts the "
            "previous limit back, unless something else has changed the limit "
            "since; a second Ctrl-C, which ends that teardown, can leave the "
            "limit lifted. The docker commands PANTHER starts meanwhile inherit "
            "it. "
            "The setup never changes the kernel's core pattern. Default: True."
        ),
    )
    auto_backtrace: bool = Field(
        default=True,
        description=(
            "Automatically print a stack trace (backtrace) when the "
            "program crashes. Default: True."
        ),
    )
    backtrace_full: bool = Field(
        default=True,
        description=(
            "Include local variable values in stack traces (uses "
            "'bt full' instead of 'bt'). More verbose but more "
            "informative. Default: True."
        ),
    )
    max_backtrace_depth: int = Field(
        default=50,
        description=(
            "Maximum number of stack frames to include in a " "backtrace. Default: 50."
        ),
    )

    # -- Compilation flags for debug symbols --

    debug_symbols: bool = Field(
        default=True,
        description=(
            "Compile the IUT with -g when its image is built, so stack "
            "traces show source files and lines. It takes effect only for "
            "the first gdb entry of a test, on the services whose wrapper "
            "it is (an environment listed after gdb that wraps a service "
            "replaces gdb's wrapper there), and only when the IUT's build "
            "file takes compile flags: picoquic's and picoquic_shadow's "
            "(which also compile picotls with them), lsquic's (not its "
            "BoringSSL) and ping_pong's. Such an image "
            "gets its own tag; any other IUT runs as built, which a log "
            "line says. False adds no -g; it does not remove symbols the "
            "project compiles in itself. With False and no "
            "optimization_level, no flag is passed and the plain debug "
            "image is used. Default: True."
        ),
    )
    optimization_level: Optional[str] = Field(
        default=None,
        description=(
            "Optimization level the IUT is compiled with, as -O<level>, "
            "beside debug_symbols' -g and under the same conditions: 'O0' "
            "(no optimization, best for debugging), 'O1', 'O2', 'O3' "
            "(maximum optimization), 'Os' (optimize for size), 'Og' "
            "(optimize for debugging). null passes no -O flag, so the "
            "project's own level stays. Default: null."
        ),
    )

    # -- AddressSanitizer integration --

    enable_asan: bool = Field(
        default=False,
        description=(
            "Enable AddressSanitizer (ASan) for memory error "
            "detection. Detects buffer overflows, use-after-free, and "
            "other memory errors with lower overhead than Valgrind. "
            "Requires recompilation with -fsanitize=address. "
            "Default: False."
        ),
    )
    asan_options: List[str] = Field(
        default_factory=lambda: [
            "symbolize=1",
            "print_stacktrace=1",
            "check_initialization_order=1",
            "strict_init_order=1",
        ],
        description=(
            "AddressSanitizer runtime options passed via the "
            "ASAN_OPTIONS environment variable. Each entry is a "
            "'key=value' pair. Default: symbolize, print_stacktrace, "
            "check_initialization_order, strict_init_order."
        ),
    )

    # -- GDB automation options --

    run_command: str = Field(
        default="run",
        description=(
            "Initial GDB command to execute when the session starts, on one "
            "line, not 'EOF' (refused at load otherwise); a command to run "
            "before it goes in init_commands. "
            "'start' stops first at main: GDB writes the core file there "
            "(with save_core_dump and enable_core_dumps) and runs the error "
            "analysis (with auto_backtrace), then continues the program. A "
            "later signal stop, a crash among them, gets no core file and no "
            "analysis, only the exit status. The later stops at the script's "
            "own breakpoints and catchpoints run their commands as during "
            "'run' (the syscall log, the analysis at an error breakpoint). "
            "GDB resumes the program at most 1000 times in all: the first "
            "time from the stop that ended the run command (main under "
            "'start'), each later time from a later stop that has no "
            "commands (a signal stop, a breakpoint set by init_commands); if "
            "the program then still runs, GDB ends it and exits 0. "
            "Default: 'run' (start the program immediately)."
        ),
    )
    break_on_signals: List[str] = Field(
        default_factory=lambda: ["SIGSEGV", "SIGABRT", "SIGFPE"],
        description=(
            "List of signal names that GDB should automatically break "
            "on, each on one line (refused at load otherwise). "
            "Default: ['SIGSEGV', 'SIGABRT', 'SIGFPE']."
        ),
    )
    break_on_exceptions: bool = Field(
        default=True,
        description=(
            "Set catchpoints on C++ exceptions: each throw, catch and "
            "rethrow leaves its stop line in the GDB session log, and the "
            "program continues. "
            "Default: True."
        ),
    )

    # -- Output configuration --

    output_format: str = Field(
        default="detailed",
        description=(
            "Which built-in sections the error analysis (auto_backtrace) "
            "prints. 'minimal': the stack trace ('bt full' or 'bt', as "
            "backtrace_full says) and, last, the signal information. "
            "'standard': also the registers and the current instruction. "
            "'detailed': also the process state, the memory map and, with "
            "backtrace_full, the thread list and each thread's backtrace. "
            "The level does not shorten post_crash_commands, which run at "
            "every level, after the built-in sections and before the signal "
            "information: with their default, even 'minimal' prints the "
            "registers, the local variables, the disassembly and every "
            "thread's backtrace, among others. Without auto_backtrace no "
            "analysis runs and the level changes nothing. Default: 'detailed'."
        ),
    )
    save_gdb_log: bool = Field(
        default=True,
        description=(
            "Keep the complete GDB session log as an output of the run. "
            "When False, the log is not registered as an output and is "
            "removed after the run (after the stack trace is extracted "
            "from it). Default: True."
        ),
    )
    save_core_dump: bool = Field(
        default=True,
        description=(
            "Write a core file for post-mortem analysis when the program "
            "stopped (for example on a signal) instead of exiting: GDB "
            "runs 'generate-core-file' after the run, and the core file "
            "is registered as an output. Needs enable_core_dumps. When "
            "False, GDB writes no core file and none is registered. Core "
            "dumps can be large. "
            "Default: True."
        ),
    )

    # -- Timeout configuration --

    execution_timeout: int = Field(
        default=300,
        ge=0,
        description=(
            "Maximum execution time in seconds for the debugged "
            "process before it is forcefully terminated. "
            "Must be 0 or more; 0 disables the timeout. "
            "Default: 300 (5 minutes)."
        ),
    )

    # -- Additional GDB commands --

    init_commands: List[str] = Field(
        default_factory=list,
        description=(
            "Custom GDB commands to run at session startup, before "
            "the program is launched. Example: "
            "['set pagination off', 'set print pretty on']. "
            "Each entry is one line, not 'EOF' (refused at load otherwise): a "
            "block such as commands ... end is one entry for each of its lines. "
            "A breakpoint set here stops the program, except at the "
            "location of a stop the script already sets (bind, connect, "
            "listen, exit, _exit, abort, __assert_fail, __stack_chk_fail, "
            "malloc_printerr, a caught syscall or C++ exception): that "
            "stop's commands continue the program. "
            "Default: [] (empty)."
        ),
    )
    post_crash_commands: List[str] = Field(
        default_factory=lambda: [
            "info registers",
            "info locals",
            "info args",
            "disassemble",
            "info sharedlibrary",
            "info files",
            "info signals",
            "thread apply all bt",
        ],
        description=(
            "GDB commands the error analysis runs, in this order, after "
            "the stack trace (only with auto_backtrace). The analysis runs "
            "each time the program hits an error breakpoint "
            "(__stack_chk_fail, abort, __assert_fail or malloc_printerr), "
            "and once after the run when the program stopped on a signal, "
            "at a breakpoint set by init_commands, or at main (the first "
            "stop of run_command 'start'). "
            "Each entry is one line (refused at load otherwise), which the "
            "script indents by two spaces: define a command that holds a Python "
            "block in init_commands, and name it here. "
            "Default: info registers, info locals, info "
            "args, disassemble, info sharedlibrary, info files, info "
            "signals, thread apply all bt."
        ),
    )

    # -- Environment variables for debugging --

    debug_env_vars: dict = Field(
        default_factory=lambda: {
            "MALLOC_CHECK_": "2",
            "LIBC_FATAL_STDERR_": "1",
            "SEGFAULT_SIGNALS": "all",
        },
        description=(
            "Environment variables injected into the debugged process, "
            "each set by one 'set environment' line of the GDB script "
            "before the run; GDB drops a value's leading and trailing "
            "whitespace. Refused at load: a name or value of more than one "
            "line, a name that is not a string, an empty name or one of white "
            "space only, and a name with a space or =, which GDB's set "
            "environment splits on. Quote YAML "
            "keys such as ON, yes or 42, which YAML otherwise reads as a "
            "boolean or a number. "
            "MALLOC_CHECK_=2: abort on glibc malloc corruption. "
            "LIBC_FATAL_STDERR_=1: print fatal errors to stderr. "
            "SEGFAULT_SIGNALS=all: catch all segfault variants."
        ),
    )

    # Universal validators for flexible type conversion
    @field_validator("max_backtrace_depth", mode="before")
    @classmethod
    def validate_backtrace_depth(cls, v):
        """Convert string/float to integer for backtrace depth."""
        return validate_integer_field(v, "max_backtrace_depth")

    @field_validator("execution_timeout", mode="before")
    @classmethod
    def validate_execution_timeout(cls, v: Any) -> int:
        """Convert string/float to integer for execution timeout.

        Args:
            v: The configured value: an integer, or a numeric string or float.

        Returns:
            int: The timeout in seconds, 0 or more (0 disables the timeout).

        Raises:
            ValueError: If the value is a boolean, is not an integer, or is
                below 0.
        """
        negative = False
        if isinstance(v, float) or (
            # float() also reads an underscore and other scripts' digits; the
            # conversion below does not, and refuses such a spelling by name,
            # so its sign is not read here.
            isinstance(v, str)
            and v.strip().isascii()
            and "_" not in v
        ):
            try:
                negative = float(v) < 0
            except ValueError:
                # Not a number: the conversion below refuses it.
                negative = False
        if isinstance(v, bool) or negative:
            # Checked before the conversion, so a negative value such as
            # '-0.5' and a boolean get this message, not the conversion's.
            raise ValueError(
                f"execution_timeout must be a non-negative integer, not {v!r}"
            )
        timeout = validate_integer_field(v, "execution_timeout")
        if timeout < 0:
            raise ValueError(
                f"execution_timeout must be a non-negative integer, not {v!r}"
            )
        return timeout

    @field_validator("debug_env_vars")
    @classmethod
    def validate_debug_env_vars(cls, v: dict) -> dict:
        """Refuse a name GDB cannot set, and a line break in a name or value.

        Each variable is one 'set environment <name>=<value>' line of the GDB
        script, which is written through a shell here-document. GDB ends the
        name at the first space or '=', and a name that is empty or only white
        space is an error that ends the script before the program starts.

        Args:
            v: The debug_env_vars mapping.

        Returns:
            dict: The mapping, unchanged.

        Raises:
            ValueError: A name is not a string, is empty or only white space,
                or contains a space or '=', or a name or value contains a
                newline or carriage return.
        """
        for name, value in v.items():
            if not isinstance(name, str):
                raise ValueError(
                    f"debug_env_vars {name!r}: a name must be a string, and "
                    "this is the name as YAML reads it; put a name such as ON, "
                    "yes or 42 in quotes"
                )
            if not name.strip(string.whitespace):
                raise ValueError(
                    f"debug_env_vars {name!r}: a name may not be empty or only "
                    "white space"
                )
            if any(char in name or char in str(value) for char in "\n\r"):
                raise ValueError(
                    f"debug_env_vars {name!r}: a name or value may not "
                    "contain a newline or carriage return"
                )
            if " " in name or "=" in name:
                raise ValueError(
                    f"debug_env_vars {name!r}: a name may not contain a space or '='"
                )
        return v

    @field_validator(
        "asan_options", "break_on_signals", "init_commands", "post_crash_commands"
    )
    @classmethod
    def validate_one_line_entries(cls, v: List[str], info: ValidationInfo) -> List[str]:
        """Refuse a list entry that would not stay one line of the GDB script.

        Each entry is written into one line of the GDB script (the asan_options
        together into one 'set environment ASAN_OPTIONS=...' line), which is
        written through a shell here-document: a line of an entry that reads as
        the here-document's end would hand the lines after it to the shell. An
        init_commands entry is a whole line of the script, so it may not be
        that end itself; the other fields' entries have text before them.

        Args:
            v: The field's list.
            info: Names the field.

        Returns:
            list: The list, unchanged.

        Raises:
            ValueError: An entry contains a newline or carriage return, or an
                init_commands entry is 'EOF'.
        """
        for entry in v:
            if any(char in entry for char in "\n\r"):
                raise ValueError(
                    f"{info.field_name} entry {entry!r}: an entry may not contain "
                    "a newline or carriage return"
                )
            if info.field_name == "init_commands" and entry == _HERE_DOCUMENT_END:
                raise ValueError(
                    f"init_commands entry {entry!r}: this line would end the "
                    "script that PANTHER writes for gdb"
                )
        return v

    @field_validator("run_command")
    @classmethod
    def validate_run_command(cls, v: str) -> str:
        """Refuse a run command that would not stay one line of the GDB script.

        It is a whole line of the script, which is written through a shell
        here-document, so it may not be that document's end either.

        Args:
            v: The run_command text.

        Returns:
            str: The text, unchanged.

        Raises:
            ValueError: The text contains a newline or carriage return, or is
                'EOF'.
        """
        if any(char in v for char in "\n\r"):
            raise ValueError(
                f"run_command {v!r}: the command may not contain a newline or "
                "carriage return"
            )
        if v == _HERE_DOCUMENT_END:
            raise ValueError(
                f"run_command {v!r}: this line would end the script that PANTHER "
                "writes for gdb"
            )
        return v

    @field_validator("optimization_level")
    @classmethod
    def validate_optimization_level(cls, v):
        """Validate optimization level: null or one of the six levels."""
        valid_levels = ["O0", "O1", "O2", "O3", "Os", "Og"]
        if v is not None and v not in valid_levels:
            raise ValueError(f"Optimization level must be one of {valid_levels}")
        return v

    @field_validator("output_format", mode="before")
    @classmethod
    def saved_output_format(cls, v):
        """Count the old saved default as not set."""
        return base_output_format_counts_as_unset(cls, v)

    @field_validator("output_format")
    @classmethod
    def validate_output_format(cls, v):
        """Validate output format."""
        valid_formats = ["minimal", "standard", "detailed"]
        if v not in valid_formats:
            raise ValueError(f"Output format must be one of {valid_formats}")
        return v
