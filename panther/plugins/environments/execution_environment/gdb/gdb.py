"""GDB debugger execution environment plugin."""

import logging
import shlex
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

"""
GDB debugging execution environment for systematic crash analysis and stack trace generation.

This environment provides comprehensive debugging capabilities with automatic stack traces,
debug symbols, and crash analysis for PANTHER services.
"""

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
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)
from panther.plugins.services.services_interface import IServiceManager

if TYPE_CHECKING:
    from panther.config.core.models.experiment import TestConfig
    from panther.config.core.models.global_config import GlobalConfig
    from panther.plugins.environments.execution_environment.execution_environment_interface import (
        IExecutionEnvironment,
    )
    from panther.plugins.plugin_manager import PluginManager


@register_plugin(
    plugin_type=PluginType.EXECUTION_ENVIRONMENT,
    name="gdb",
    version="1.0.0",
    description="GDB debugging environment for crash analysis and stack traces",
    author="PANTHER Team",
    capabilities=["debugging", "stack_traces", "crash_analysis", "core_dumps"],
    external_dependencies=["gdb"],
    runtime_mode="debug",
)
class GdbEnvironment(BaseExecutionEnvironment):
    """GDB debugging execution environment.

    This environment provides systematic debugging capabilities including:
    - Automatic stack traces on crashes
    - Debug symbol compilation
    - Core dump generation and analysis
    - AddressSanitizer integration
    - Comprehensive crash reporting
    """

    def __init__(
        self,
        env_config_to_test: GdbConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ):
        """Initialize the GDB debugging environment."""
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )

        self.target_platform = target_platform
        # PANTHER's own core-size limit before this environment lifted it;
        # None while it has lifted nothing.
        self._core_limit_before_lift: Optional[Tuple[int, int]] = None
        # The core-size limit this environment's last lift set.
        self._lifted_core_limit: Optional[Tuple[int, int]] = None

    def is_service_compatible(self, service: IServiceManager) -> bool:
        """Say whether the service's implementation allows gdb debugging.

        Args:
            service: A service manager the environment selected.

        Returns:
            bool: False if the implementation sets debug_compatible to false.
        """
        implementation = getattr(service.service_config_to_test, "implementation", None)
        if getattr(implementation, "debug_compatible", True):
            return True
        self.logger.debug(
            "Skipping GDB debugging for %s (not debug compatible)",
            getattr(service, "service_name", service.__class__.__name__),
        )
        return False

    def _setup_plugin_specific_environment(
        self, services_managers: List[IServiceManager], timestamp: str
    ):
        """Set up GDB debugging for each service it is given.

        Args:
            services_managers: The service managers setup_environment passes:
                the ones the environment selected and is_service_compatible
                accepts
            timestamp: Timestamp for this execution (used for file naming)
        """
        for service in services_managers:
            # Create command builder using shared utilities
            command_builder = create_execution_environment_builder(
                service=service,
                environment_name="gdb",
                timestamp=timestamp,
                register_output_callback=self.register_output_file,
                logger=self.logger,
            )

            save_gdb_log = self._get_config_value("save_gdb_log")
            save_core_dump = self._get_config_value("save_core_dump")
            enable_core_dumps = self._get_config_value("enable_core_dumps")
            # GDB writes a core file only when both flags allow it
            write_core_dump = save_core_dump and enable_core_dumps
            output_paths = command_builder.output_file_manager

            # GDB writes its session log whatever save_gdb_log says: the stack
            # trace is extracted from it. Only a kept log is an output.
            if save_gdb_log:
                gdb_log_file = command_builder.register_output_file(
                    file_type="gdb_log",
                    extension="log",
                    description="GDB session log",
                )
            else:
                gdb_log_file = output_paths.generate_output_path(
                    command_builder.service_name, "gdb_log", timestamp, "log"
                )

            if write_core_dump:
                core_dump_file = command_builder.register_output_file(
                    file_type="core_dump",
                    extension="core",
                    description="Core dump file",
                )
            else:
                core_dump_file = output_paths.generate_output_path(
                    command_builder.service_name, "core_dump", timestamp, "core"
                )

            stack_trace_file = command_builder.register_output_file(
                file_type="stack_trace",
                extension="trace",
                description="Stack trace output",
            )

            auto_backtrace = self._get_config_value("auto_backtrace", True)

            # Create GDB script for automated debugging
            gdb_script = self._create_gdb_script(
                gdb_log_file,
                auto_backtrace,
                debug_env_vars=self._get_debug_env_vars(core_dump_file),
                core_dump_file=core_dump_file if write_core_dump else None,
            )

            gdb_script_file = command_builder.register_output_file(
                file_type="gdb_script",
                extension="gdb",
                description="GDB automation script",
            )

            setup_commands = self._gdb_setup_commands(
                gdb_script,
                gdb_script_file,
                getattr(service, "service_name", service.__class__.__name__),
                enable_core_dumps,
            )

            # Add the GDB wrapper using shared architecture
            command_builder.add_wrapper_command(
                description="Setup GDB debugging for " + command_builder.service_name,
                is_critical=False,
                setup_commands=setup_commands,
                main_command_wrapper=self.to_command(gdb_script_file),
            )

            # Add post-processing for stack trace analysis
            if auto_backtrace:
                command_builder.add_post_processing(
                    input_file=gdb_log_file,
                    output_file=stack_trace_file,
                    processing_command=self._stack_trace_command(
                        gdb_log_file, stack_trace_file, command_builder.service_name
                    ),
                    description="Extract stack trace from GDB log",
                    file_type="stack_trace",
                    error_message="Failed to extract stack trace from GDB output",
                )

            # A log that is not kept goes once the stack trace is taken from it
            if not save_gdb_log:
                command_builder.add_post_processing(
                    input_file=gdb_log_file,
                    output_file=gdb_log_file,
                    processing_command="rm -f " + gdb_log_file,
                    description="GDB session log removal",
                    error_message="Failed to remove the GDB session log",
                )

            # Build and apply all commands to the service
            results = command_builder.build_and_apply(self.modify_service_commands)

            self.logger.info(
                "Successfully configured GDB debugging for service %s",
                command_builder.service_name,
            )
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "Applied modifications: %s", masked_command_text(results)
                )

    def _stack_trace_command(
        self, gdb_log_file: str, stack_trace_file: str, service_name: str
    ) -> str:
        """Build the shell step that takes the stack trace from GDB's log.

        A stop by PANTHER or a time limit ends GDB itself, so it writes no
        trace of the program. Without a frame in the log the trace file then
        says who ended the program, and what GDB had recorded by then: a signal
        by its name, an analysis it had begun, or no crash signal. SIGTERM and
        an analysis beside it are left out, since the stop itself may send the
        signal to the program too. A program that ended in another way leaves
        only 'No stack trace found'.

        Who ended it stands in the last start attempt of the start script's
        log: a restarted container goes on writing in the same file. A stop
        counts only with status 124, which the timeout command returns when it
        took the stop: a program that ended by itself while PANTHER asked has
        its own status, and was not stopped. GDB's own time limit,
        execution_timeout, is told from a program that returns 124 by the run
        time: past the limit no program is left that could return it.

        Args:
            gdb_log_file: Path of the GDB session log
            stack_trace_file: Path of the file the trace is written to
            service_name: Name of the service, as its start script's log has it

        Returns:
            str: One shell command of several lines
        """
        start_log = "/app/logs/" + service_name + "_entrypoint.log"
        limit = self._get_config_value("execution_timeout") or 0
        # The dots stand for the apostrophe, which would end the shell's quote
        marks = " ".join(
            "-e '^\\[[^]]*\\] " + mark + "'"
            for mark in (
                "Current working directory: ",
                "PANTHER.s stop request: the command ended with status 124$",
                "WARNING: Command timed out after ",
                "WARNING: Command ended with status 124 after [0-9]* s",
            )
        )
        # Each 'then' stands on its own line and no 'case' is used: the command
        # builder reports a command with more than five semicolons as a syntax
        # error, and the start script reads this step inside $(...), which bash
        # 3.2 ends at an unpaired ')', such as a case pattern's.
        # -a: a log that holds binary bytes is still read as text
        return f"""grep -A 50 -a '#0 ' {gdb_log_file} > {stack_trace_file} || {{
        ended=$(grep -a -o {marks} {start_log} 2>/dev/null | tail -n 1)
        seconds=${{ended#*status 124 after }}
        if [ "${{ended#*stop request: }}" != "$ended" ]
        then
            ended="PANTHER stopped"
        elif [ "${{ended#*Command timed out after }}" != "$ended" ]
        then
            ended="the run timeout ended"
        elif [ {limit} -gt 0 ] && [ "$seconds" != "$ended" ] &&
            [ "${{seconds% s}}" -ge {limit} ]
        then
            ended="gdb's time limit (execution_timeout) ended"
        else
            ended=""
        fi
        recorded=$(grep -a -o 'received signal SIG[A-Z0-9+]*' {gdb_log_file} |
            grep -v 'SIGTERM$' | tail -n 1)
        if [ -n "$recorded" ]
        then
            recorded="recorded ${{recorded##* }}, but no stack trace"
        elif grep -a -q '=== ERROR DETECTED ===' {gdb_log_file} &&
            ! grep -a -q 'received signal SIGTERM' {gdb_log_file}
        then
            recorded="begun to analyse an error, but had written no stack trace"
        else
            recorded="recorded no crash signal"
        fi
        said="No stack trace found"
        if [ -n "$ended" ]
        then
            said="$said: $ended the program; by then gdb had $recorded"
        fi
        echo "$said" > {stack_trace_file}
    }}"""

    def _build_gdb_command(self, gdb_binary: str, gdb_script_file: str) -> str:
        """Build the GDB command with configured options.

        Args:
            gdb_binary: Path to GDB binary
            gdb_script_file: Path to GDB script file

        Returns:
            str: Complete GDB command
        """
        execution_timeout = self._get_config_value("execution_timeout")

        # Basic GDB command structure
        # GDB's --args expects the executable immediately, with no -- separator
        # (unlike strace)
        # GDB runs -ex after the script even when a GDB error ended the script,
        # so the program is resumed and its status reaches the exit code
        gdb_cmd_parts = [
            gdb_binary,
            "--batch",
            "--quiet",
            "--command=" + gdb_script_file,
            "-ex",
            "deliver_and_exit",
            "--args",
        ]

        gdb_cmd = " ".join(gdb_cmd_parts)

        # Add timeout wrapper
        if execution_timeout:
            gdb_cmd = "timeout " + str(execution_timeout) + " " + gdb_cmd

        return gdb_cmd

    def _gdb_setup_commands(
        self,
        gdb_script: str,
        gdb_script_file: str,
        service_name: str,
        enable_core_dumps: bool,
    ) -> List[str]:
        """Build the setup commands that run before the wrapped service.

        Args:
            gdb_script: The GDB script content
            gdb_script_file: Path to GDB script file
            service_name: Name of the service for logging
            enable_core_dumps: True tries to lift the core-size limit; when
                it cannot (a finite hard limit without CAP_SYS_RESOURCE), it
                logs that to the setup log and raises the soft limit to the
                hard one (under Docker Compose the container's limit is
                already unlimited). False sets it, soft and hard, to 0, which
                GDB, the service and every program the entrypoint starts
                afterwards inherit, another execution environment's wrapper
                included

        Returns:
            List[str]: The script-writing command, and the GDB availability
            check, whose log names the configured GDB binary and which ends
            with the core-size limit line
        """
        gdb_binary = self._get_config_value("gdb_binary", "/usr/bin/gdb")

        setup_commands = []

        # Create GDB script file using HERE document approach (safer than f-strings)
        # Split into separate lines to ensure proper EOF termination
        script_creation_cmd = (
            "cat > " + gdb_script_file + " << 'EOF'\n" + gdb_script + "\nEOF"
        )
        setup_commands.append(script_creation_cmd)

        # Add GDB availability check without f-strings
        log_file = "/app/logs/" + service_name + "_gdb_exec_env_setup.log"

        # The core-size limit follows enable_core_dumps. With True the setup
        # tries to lift it. A plain 'ulimit -c unlimited' sets the soft and the
        # hard limit together, so under a finite hard limit without
        # CAP_SYS_RESOURCE it changes neither: the setup then logs that to the
        # setup log and raises the soft limit to the hard one. Under Docker
        # Compose the container's limit is already unlimited. With False a plain
        # 'ulimit -c 0' sets the soft and the hard limit to 0, which GDB, the
        # service and every program the entrypoint starts afterwards inherit,
        # another execution environment's wrapper included; none of them can
        # raise it again without CAP_SYS_RESOURCE. Both lines end with status
        # 0, as this step must: lowering a limit always succeeds, and so does
        # raising the soft one to the hard one. The kernel's core pattern is
        # left alone: GDB's generate-core-file needs neither the pattern nor
        # the limit.
        if enable_core_dumps:
            core_limit = (
                "ulimit -c unlimited 2>/dev/null"
                + " || { echo 'Could not set unlimited core dumps' >> "
                + log_file
                + '; ulimit -Sc "$(ulimit -Hc)"; }'
            )
        else:
            core_limit = "# enable_core_dumps is False: core-size limit 0\nulimit -c 0"

        # The binary is shell-quoted, so a path holding a space is read as one
        # word. The listing names the path itself ('-d'), never a folder's
        # contents, and '--' keeps a path that starts with '-' from being read
        # as options, by `command -v` as by ls: without it, '-v' or '--' leaves
        # `command` no name to look up, and it reports the binary as found.
        binary = shlex.quote(gdb_binary)
        not_found = shlex.quote("ERROR: GDB not found at " + gdb_binary)
        no_file = shlex.quote("No file at " + gdb_binary)
        found = shlex.quote("GDB found at: " + gdb_binary)

        availability_check = (
            "# Check GDB availability and setup\n"
            + "touch "
            + log_file
            + "\n"
            + "touch "
            + log_file
            + ".err\n"
            + "if ! command -v -- "
            + binary
            + " >/dev/null 2>&1; then\n"
            + "    echo "
            + not_found
            + " >> "
            + log_file
            + "\n"
            + "    ls -ld -- "
            + binary
            + " >> "
            + log_file
            + " 2>&1 || echo "
            + no_file
            + " >> "
            + log_file
            + "\n"
            + '    echo "gdb on PATH: $(command -v gdb || echo none)" >> '
            + log_file
            + "\n"
            + "    dpkg -l | grep gdb >> "
            + log_file
            + " 2>&1 || echo 'gdb package not installed' >> "
            + log_file
            + "\n"
            + "else\n"
            + "    echo "
            + found
            + " >> "
            + log_file
            + "\n"
            + "    "
            + binary
            + " --version >> "
            + log_file
            + " 2>&1 || echo 'GDB version check failed' >> "
            + log_file
            + "\n"
            + "fi\n"
            + "\n"
            + "# Setup core dump handling\n"
            + core_limit
        )

        setup_commands.append(availability_check)

        return setup_commands

    def _get_config_value_or_gdb_default(self, field_name: str) -> Any:
        """Get a config value, or GdbConfig's default when the field is missing.

        Only a config that is not a GdbConfig, such as one built by hand, can
        lack a field.

        Args:
            field_name: Name of a GdbConfig field

        Returns:
            Any: The config's value, None included, or the field's default
        """
        default = GdbConfig.model_fields[field_name].get_default(
            call_default_factory=True
        )
        return self._get_config_value(field_name, default)

    def _get_debug_env_vars(self, core_dump_file: str) -> Dict[str, str]:
        """Get the environment variables of the debugged program.

        The GDB script sets each one with 'set environment' before the run.

        Args:
            core_dump_file: Path of the service's core file

        Returns:
            Dict[str, str]: CORE_DUMP_FILE (with enable_core_dumps),
            ASAN_OPTIONS (with enable_asan and asan_options) and debug_env_vars
        """
        env_vars = {}

        # Core dump setup
        if self._get_config_value("enable_core_dumps"):
            env_vars["CORE_DUMP_FILE"] = core_dump_file

        # AddressSanitizer if enabled
        if self._get_config_value("enable_asan"):
            asan_options = self._get_config_value("asan_options")
            if asan_options:
                env_vars["ASAN_OPTIONS"] = ":".join(asan_options)

        # Debug environment variables; a config without the field, or with None
        # or any other empty value ({}, "", [], 0, False), adds none
        debug_env_vars = self._get_config_value("debug_env_vars") or {}
        env_vars.update({k: str(v) for k, v in debug_env_vars.items()})

        return env_vars

    def _get_architecture_info(self) -> tuple[str, dict]:
        """Parse the target platform and return its syscall register names.

        No target platform means x86_64. A platform this method does not know
        gets no register names, so the syscall monitor prints no registers:
        a register GDB does not know is an error that ends the script.

        Returns:
            tuple[str, dict]: The architecture name, and the dict of
            detected_arch, syscall_reg, arg_regs, return_reg and arch_name.
            For an unknown platform both names are 'unknown', syscall_reg and
            return_reg are None, and arg_regs is empty.
        """
        # Use target_platform if available, otherwise detect from Docker target
        target_platform = self.target_platform

        if not target_platform:
            # Fallback to x86_64 if no target platform specified
            self.logger.debug("No target platform specified, defaulting to x86_64")
            target_platform = "linux/amd64"

        self.logger.debug(f"Using target platform: {target_platform}")

        # Parse architecture from target platform string
        # Common formats: linux/amd64, linux/arm64, linux/arm/v7, etc.
        # A platform matched below replaces these empty register names.
        arch_info = {
            "detected_arch": "unknown",
            "syscall_reg": None,
            "arg_regs": [],
            "return_reg": None,
            "arch_name": "unknown",
        }

        try:
            platform_lower = target_platform.lower()

            if "amd64" in platform_lower or "x86_64" in platform_lower:
                # On x86_64 the kernel keeps the syscall number in orig_rax
                # ($rdi is the first argument).
                arch_info.update(
                    {
                        "detected_arch": "x86_64",
                        "syscall_reg": "$orig_rax",
                        "arg_regs": ["$rdi", "$rsi", "$rdx", "$rcx"],
                        "return_reg": "$rax",
                        "arch_name": "x86_64",
                    }
                )
            elif "arm64" in platform_lower or "aarch64" in platform_lower:
                arch_info.update(
                    {
                        "detected_arch": "arm64",
                        "syscall_reg": "$x8",
                        "arg_regs": ["$x0", "$x1", "$x2", "$x3"],
                        "return_reg": "$x0",
                        "arch_name": "arm64",
                    }
                )
            elif "arm" in platform_lower:
                # ARM32 (includes arm/v7, arm/v6, etc.)
                arch_info.update(
                    {
                        "detected_arch": "arm32",
                        "syscall_reg": "$r7",
                        "arg_regs": ["$r0", "$r1", "$r2", "$r3"],
                        "return_reg": "$r0",
                        "arch_name": "arm32",
                    }
                )

            self.logger.debug(
                f"Parsed architecture: {arch_info['detected_arch']} from platform: {target_platform}"
            )

        except Exception as e:
            self.logger.debug(f"Architecture parsing failed: {e}, using no registers")

        return arch_info["detected_arch"], arch_info

    def _create_gdb_script(
        self,
        log_file: str,
        auto_backtrace: bool,
        debug_env_vars: Dict[str, str],
        core_dump_file: Optional[str],
    ) -> str:
        """Create the GDB automation script.

        Every breakpoint and catchpoint the script sets has its own command
        block that ends in continue, so the run goes on past each of them. The
        syscall catchpoint logs the call; the error breakpoints
        (__stack_chk_fail, abort, __assert_fail, malloc_printerr) run the error
        analysis first when auto_backtrace is on; the others only leave their
        stop line in the session log. A breakpoint that init_commands sets at
        the location of one of these stops does not stop either: the block of
        the stop at the same location continues the program.

        The run therefore returns when the program ends, stops on a signal,
        stops at a breakpoint set by init_commands, or, with run_command
        'start', stops at main. After such a stop the script writes the core
        file, then runs the analysis. The command deliver_and_exit, which the
        script defines before any line that can fail and GDB runs after it
        (see to_command), so also after a GDB error in the analysis, continues
        the program while it has neither exited nor been killed. Each continue
        passes the program the signal it stopped on when that signal is one of
        the script's stopping signals (break_on_signals and the built-in
        list), except SIGTRAP: GDB reports each hit of its own breakpoints and
        catchpoints as a SIGTRAP stop, so SIGTRAP's handle line says nopass,
        and a genuine trap is not delivered to the program either. That line
        comes after every handle line the script itself writes; a handle line
        in init_commands, written later, or in post_crash_commands, run later
        inside analyze_error, wins. The loop is GDB Python, after whose
        continue GDB still runs a breakpoint's commands, so every stop of the
        script's own breakpoints and catchpoints is logged, and analysed at an
        error breakpoint, as during the run. Only a stop with no commands (a
        signal stop, or a breakpoint set by init_commands) ends a continue of
        the loop, at most 1000 times. GDB then exits with the program's exit
        code, or with 128 plus the number of the signal that ended it. A signal
        stop after the first gets no core file and no analysis. GDB exits 0
        instead when the program still runs after the last continue, and 1 on a
        GDB error outside the block after the run, for example in a
        breakpoint's commands during deliver_and_exit, or when no program runs.
        The loop needs a GDB built with Python.

        Args:
            log_file: Path of the GDB session log; the error analysis writes
                into it, and the post-run extraction takes the stack trace
                from it
            auto_backtrace: Whether the script defines the error analysis and
                runs it at the error breakpoints and after a stop; the config's
                output_format chooses the analysis's built-in sections
            debug_env_vars: Variables set in the debugged program's environment,
                one 'set environment' line each before the run command
            core_dump_file: Where GDB writes a core file after the run when the
                program stopped instead of exiting or being killed by a signal;
                None writes no core file

        Returns:
            str: The GDB script
        """
        analysis = ["analyze_error"] if auto_backtrace else []

        def stop(line: str, commands: Optional[List[str]] = None) -> List[str]:
            # The block follows its own breakpoint or catchpoint directly: an
            # unnumbered 'commands' binds to the last one set.
            return (
                [line, "commands"]
                + ["  " + command for command in commands or []]
                + ["  continue", "end"]
            )

        # The deliver step's continues return at most this many times, so a
        # program that keeps stopping (one that ignores SIGPIPE stops on each
        # broken pipe) cannot keep GDB in the loop; past it GDB exits 0. A stop
        # at one of the script's breakpoints or catchpoints runs its commands,
        # whose continue resumes the program inside the same continue, so only
        # a stop with no commands counts: a signal stop or a breakpoint set by
        # init_commands
        max_deliveries = 1000

        # Continue the program until it exits or is killed (each continue
        # passes it the signal it stopped on, except SIGTRAP and, under GDB's
        # default nopass, SIGINT), then exit with its status: the exit code, or
        # 128 plus the fatal signal. GDB runs a breakpoint's commands after a
        # continue from Python but not after one inside a user command's while
        # loop, so the loop is GDB Python, whose lines start at column 0 (GDB
        # hands them to Python as written). It is defined before any line that
        # can fail, the logging lines among them.
        script_lines = [
            "# GDB automation script for PANTHER debugging - Enhanced strace-like monitoring",
            "",
            "# === DELIVER THE STOP, THEN EXIT WITH THE PROGRAM STATUS ===",
            "define deliver_and_exit",
            "  python",
            "deliveries = 0",
            "while deliveries < " + str(max_deliveries) + ":",
            '    exit_code = gdb.parse_and_eval("$_exitcode").type.code',
            '    exit_signal = gdb.parse_and_eval("$_exitsignal").type.code',
            "    if exit_code != gdb.TYPE_CODE_VOID"
            + " or exit_signal != gdb.TYPE_CODE_VOID:",
            "        break",
            "    deliveries += 1",
            '    gdb.execute("continue")',
            "  end",
            "  echo '\\n=== EXECUTION COMPLETED ===\\n'",
            "  info program",
            "  if !$_isvoid($_exitcode)",
            "    quit $_exitcode",
            "  end",
            "  if !$_isvoid($_exitsignal)",
            "    quit 128 + $_exitsignal",
            "  end",
            "  quit",
            "end",
            "",
            "set logging file " + log_file,
            "set logging on",
            "set confirm off",
            "set print pretty on",
            "set print object on",
            "set print static-members on",
            "set print vtbl on",
            "set print demangle on",
            "set demangle-style gnu-v3",
            "set pagination off",
            "set height 0",
            "set width 0",
        ]

        # The user commands are defined before the first block that calls them.
        # Define comprehensive error analysis function (enhanced strace-like output)
        if auto_backtrace:
            max_depth = self._get_config_value_or_gdb_default("max_backtrace_depth")
            backtrace_full = self._get_config_value("backtrace_full")
            # output_format chooses the built-in sections: minimal prints the
            # stack trace and the signal information, standard adds the
            # registers and the current instruction, and every other value
            # (detailed) also prints the process state, the memory map and,
            # with backtrace_full, the threads. The sections keep one order
            # at every level, and post_crash_commands run at every level.
            output_format = self._get_config_value("output_format")
            detailed = output_format not in ("minimal", "standard")
            with_registers = output_format != "minimal"

            # The command processor reads a shell function only from a command's
            # first line, and the script's lines follow the write's first line in
            # a here-document, so a line may hold "function " or "() {".
            # A GDB error ends a command list, skipping the continue after it,
            # so the analysis writes into the session log as it is and leaves
            # logging on: later frames reach the log too.
            script_lines.extend(
                [
                    "",
                    "# === COMPREHENSIVE ERROR ANALYSIS ===",
                    "define analyze_error",
                    "  echo '\\n=== ERROR DETECTED ===\\n'",
                ]
            )
            if detailed:
                script_lines.extend(
                    [
                        "  echo '\\n--- Process State ---\\n'",
                        "  info program",
                        "  info proc",
                    ]
                )
            if with_registers:
                script_lines.extend(
                    [
                        "  echo '\\n--- Registers ---\\n'",
                        "  info registers",
                    ]
                )
            if detailed:
                script_lines.extend(
                    [
                        "  echo '\\n--- Memory Layout ---\\n'",
                        "  info proc mappings",
                    ]
                )

            # The stack trace comes before the instruction dump, which fails
            # when the program stopped at an address it cannot read (a call
            # through a null function pointer) and so ends the analysis
            if backtrace_full:
                script_lines.extend(
                    [
                        "  echo '\\n--- Full Stack Trace ---\\n'",
                        "  bt full " + str(max_depth),
                    ]
                )
                if detailed:
                    script_lines.extend(
                        [
                            "  echo '\\n--- Thread Information ---\\n'",
                            "  info threads",
                            "  thread apply all bt 10",
                        ]
                    )
            else:
                script_lines.extend(
                    [
                        "  echo '\\n--- Stack Trace ---\\n'",
                        "  bt " + str(max_depth),
                    ]
                )

            if with_registers:
                script_lines.extend(
                    [
                        "  echo '\\n--- Current Instruction ---\\n'",
                        "  x/5i $pc",
                    ]
                )

            # Add post-crash commands with strace-like syscall analysis
            for cmd in self._get_config_value_or_gdb_default("post_crash_commands"):
                script_lines.append("  " + cmd)

            script_lines.extend(
                [
                    "  echo '\\n--- Syscall Context ---\\n'",
                    "  # Try to show syscall information if available",
                    # si_addr is no member of $_siginfo itself: naming it there
                    # is an error, which would end the analysis at every stop
                    "  if ($_siginfo)",
                    '    printf "Signal info: si_signo=%d, si_code=%d, si_addr=%p\\n", $_siginfo.si_signo, $_siginfo.si_code, $_siginfo._sifields._sigfault.si_addr',
                    "  end",
                    "end",
                ]
            )

        # Get architecture-specific register info
        arch_name, arch_info = self._get_architecture_info()

        # Define architecture-aware syscall monitoring function; the syscall
        # catchpoint calls it whatever auto_backtrace says
        script_lines.extend(
            [
                "",
                "# === ARCHITECTURE-AWARE SYSCALL MONITORING ===",
                f"# Target architecture: {arch_name}",
                "define monitor_syscall",
            ]
        )

        syscall_reg = arch_info["syscall_reg"]
        if syscall_reg:
            script_lines.extend(
                [
                    "  # Architecture-specific register handling",
                    f'  printf "SYSCALL [{arch_name}]: %ld\\n", (long){syscall_reg}',
                    f'  printf "Args [{arch_name}]: "',
                ]
            )

            # Add argument register printing
            for i, reg in enumerate(arch_info["arg_regs"][:4]):
                if i > 0:
                    script_lines.append('  printf ", "')
                script_lines.append(f'  printf "arg{i}=%ld", (long){reg}')

            return_reg = arch_info["return_reg"]
            script_lines.extend(
                [
                    '  printf "\\n"',
                    f'  printf "Return [{arch_name}]: %ld\\n", (long){return_reg}',
                ]
            )
        else:
            # A register name GDB does not know is an error that ends the
            # script, so an unknown platform prints none
            script_lines.append(
                "  # No register names are known for this platform;"
                " the catchpoint line names the call"
            )
        script_lines.append("end")

        # System call monitoring, bounded to the socket lifecycle and the exit
        # calls: catching every syscall would stop the program twice on each
        # send and receive for the whole run
        script_lines.extend(
            [
                "",
                "# === SYSTEM CALL MONITORING ===",
                "# Log each socket lifecycle call at its entry and its return,",
                "# and each exit call at its entry (an exit call does not return)",
                *stop(
                    "catch syscall socket bind connect listen accept accept4"
                    " exit exit_group",
                    ["monitor_syscall"],
                ),
            ]
        )

        # Add signal handling with strace-like comprehensiveness
        break_signals = self._get_config_value_or_gdb_default("break_on_signals")
        script_lines.extend(
            [
                "",
                "# === ENHANCED SIGNAL MONITORING ===",
            ]
        )

        # Add comprehensive signal monitoring (more than strace)
        comprehensive_signals = break_signals + [
            "SIGBUS",
            "SIGILL",
            "SIGTRAP",
            "SIGPIPE",
            "SIGTERM",
        ]
        # pass: a continue after the stop hands the program the signal it
        # stopped on (GDB does not pass SIGINT by default). The lines follow
        # the configured entries, then the built-in list, each signal once, so
        # two runs of one config write the same script
        for signal in dict.fromkeys(comprehensive_signals):
            if signal != "SIGTRAP":
                script_lines.append("handle " + signal + " stop print pass")
        # SIGTRAP stops with nopass: GDB reports each hit of its own
        # breakpoints and catchpoints as a SIGTRAP stop, and with pass would
        # hand the program a SIGTRAP on every resume from one; a genuine trap
        # is not delivered. handle changes only the flags it is given, and an
        # entry may reach SIGTRAP by its number or a range (5, 1-15) and set
        # pass, so this line comes after every handle line the script itself
        # writes; a handle line in init_commands, written later, or in
        # post_crash_commands, run later inside analyze_error, wins
        script_lines.append("handle SIGTRAP stop print nopass")

        # Add exception handling for C++
        if self._get_config_value("break_on_exceptions"):
            script_lines.extend(
                [
                    "",
                    "# === C++ EXCEPTION MONITORING ===",
                    "# Each throw, catch and rethrow is logged,",
                    "# and the program continues",
                    *stop("catch throw"),
                    *stop("catch catch"),
                    *stop("catch rethrow"),
                ]
            )

        # Add memory error detection with deferred breakpoints (will be set when symbols load)
        script_lines.extend(
            [
                "",
                "# === MEMORY ERROR DETECTION ===",
                "# Set deferred breakpoints - these will be applied when symbols become available",
                "set breakpoint pending on",
                "",
                "# The error breakpoints run the error analysis, then continue;",
                "# the exit breakpoints only log the call",
                *stop("break __stack_chk_fail", analysis),  # Stack overflow detection
                *stop("break abort", analysis),  # Abort calls
                *stop("break _exit"),  # Exit calls
                *stop("break exit"),  # Exit calls
                *stop("break __assert_fail", analysis),  # Assertion failures
                *stop("break malloc_printerr", analysis),  # Heap corruption
            ]
        )

        # Add network call monitoring with deferred breakpoints
        script_lines.extend(
            [
                "",
                "# === NETWORK CALL MONITORING ===",
                "# Each call is logged and the program continues;",
                "# the breakpoints are deferred until symbols load",
                *stop("break connect"),  # Connection attempts
                *stop("break bind"),  # Bind attempts
                *stop("break listen"),  # Listen attempts
            ]
        )

        # Add initialization commands; a breakpoint set here has no block, so
        # the program stops at it, unless a stop above has the same location:
        # that stop's block continues the program
        init_commands = self._get_config_value("init_commands")
        if init_commands:
            script_lines.extend(
                [
                    "",
                    "# === CUSTOM INITIALIZATION ===",
                ]
            )
            script_lines.extend(init_commands)

        script_lines.append("")

        # The debugged program's environment, set before it starts
        if debug_env_vars:
            script_lines.append("# === DEBUGGED PROGRAM ENVIRONMENT ===")
            script_lines.extend(
                "set environment " + name + "=" + value
                for name, value in debug_env_vars.items()
            )
            script_lines.append("")

        # Add run command with enhanced monitoring
        run_command = self._get_config_value_or_gdb_default("run_command")
        script_lines.extend(
            [
                "# === EXECUTION START ===",
                run_command,
            ]
        )

        # A program that stopped (no exit code and no exit signal) leaves a core
        # file, written first so that an error in the analysis cannot skip it,
        # and the analysis runs
        post_stop = ["generate-core-file " + core_dump_file] if core_dump_file else []
        post_stop += analysis
        if post_stop:
            script_lines.append("if $_isvoid($_exitcode) && $_isvoid($_exitsignal)")
            script_lines.extend(post_stop)
            script_lines.append("end")

        # GDB's command line runs deliver_and_exit after the script
        return "\n".join(script_lines)

    def to_command(self, gdb_script_file: str) -> str:
        """Generate the GDB wrapper prefix for the service's command.

        The session ends after execution_timeout seconds (no timeout when it
        is 0). The builder appends ' "$@"'. GDB runs the script, then the
        script's deliver_and_exit command, which resumes the program and
        exits with its status even when a GDB error ended the script.

        Args:
            gdb_script_file: Path to the GDB automation script

        Returns:
            str: 'timeout <execution_timeout> <gdb> --batch --quiet
            --command=<script> -ex deliver_and_exit --args'
        """
        gdb_binary = self._get_config_value("gdb_binary", "/usr/bin/gdb")
        return self._build_gdb_command(gdb_binary, gdb_script_file)

    def update_environment(
        self,
        execution_environment: List["IExecutionEnvironment"],
        global_config: "GlobalConfig",
        plugin_manager: Optional["PluginManager"],
        services_managers: List[IServiceManager],
        test_config: "TestConfig",
    ) -> None:
        """Update environment for GDB debugging execution.

        setup_environment calls it after the plugin-specific setup, in
        PANTHER's own process. Only when enable_core_dumps is true does it
        try to lift that process's core-size limit, soft and hard, to
        unlimited; where that is refused (a finite hard limit without
        CAP_SYS_RESOURCE) it raises the soft limit to the hard one. The lift
        lasts until the test's teardown (teardown_environment) puts back
        the limit it replaced; the docker commands PANTHER starts meanwhile
        inherit it, but no container does (a container's limit comes from
        compose and the setup shell's ulimit line). With enable_core_dumps
        false, or a config without the field, the limit is left alone, as
        the setup shell's 'ulimit -c 0' reads the field too.

        Args:
            execution_environment: Current execution environment
            global_config: Global configuration
            plugin_manager: Plugin manager instance
            services_managers: List of service managers
            test_config: Test configuration
        """
        # Add any GDB-specific environment updates here
        self.logger.debug("Updated environment for GDB debugging execution")

        if not self._get_config_value("enable_core_dumps"):
            return

        # Lift PANTHER's own core-size limit if possible
        try:
            import resource

            before = resource.getrlimit(resource.RLIMIT_CORE)
            lifted = (resource.RLIM_INFINITY, resource.RLIM_INFINITY)
            refusal = None
            # Try to enable core dumps (may require privileges)
            try:
                resource.setrlimit(resource.RLIMIT_CORE, lifted)
            except ValueError as e:
                # The hard limit is finite and this process may not raise it:
                # the soft limit can still go up to it.
                refusal = e
                lifted = (before[1], before[1])
                resource.setrlimit(resource.RLIMIT_CORE, lifted)
            # Recorded before anything is logged: a Ctrl-C in a log call must
            # find what the teardown has to put back.
            # A later setup of this environment (one per service) finds the
            # limit already lifted: the limit to put back is the first one.
            if self._core_limit_before_lift is None:
                self._core_limit_before_lift = before
            self._lifted_core_limit = lifted
            if refusal is None:
                self.logger.debug("Enabled unlimited core dump size")
            else:
                self.logger.debug(
                    "Could not set an unlimited core dump size (%s); "
                    "the soft limit is now the hard one: %s",
                    refusal,
                    before[1],
                )
        except Exception as e:
            self.logger.debug(f"Could not set core dump limit: {e}")

    def teardown_environment(self) -> None:
        """Put back the core-size limit this environment's setup lifted.

        The test case's teardown calls it after a passed, a failed and a
        raising test alike, so the next test in the same process (a webapp
        server runs every experiment in one) starts from the limit PANTHER
        had. It restores only while the limit is still the one the setup set
        (unlimited, or the soft limit raised to a hard one it could not
        raise), and only when the kept limit was not already that one: of two
        gdb environments in one test, the one that lifted the
        original limit puts it back and the other, which found it lifted,
        leaves it, in either teardown order. A test stopped by Ctrl-C is
        torn down too; a second Ctrl-C, which ends that teardown, can leave
        the limit lifted.
        """
        before, self._core_limit_before_lift = self._core_limit_before_lift, None
        if before is None:
            return
        try:
            import resource

            lifted = self._lifted_core_limit
            if before == lifted or resource.getrlimit(resource.RLIMIT_CORE) != lifted:
                return
            resource.setrlimit(resource.RLIMIT_CORE, before)
            self.logger.debug("Restored the core dump size limit to %s", before)
        except Exception as e:
            self.logger.debug(f"Could not restore core dump limit: {e}")
