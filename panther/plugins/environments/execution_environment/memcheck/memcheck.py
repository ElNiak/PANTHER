"""Valgrind Memcheck memory error detector execution environment plugin.

Memcheck execution environment for memory error detection using Valgrind.

This plugin provides comprehensive memory error detection capabilities including
memory leak detection, invalid memory access detection, and uninitialized value usage.
"""

import logging
import shlex
from typing import TYPE_CHECKING, List, Optional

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
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.valgrind_report import (
    COUNTED,
    DELETE_XML_COPY,
    INCOMPLETE_XML,
    SEE_THE_REASON,
    XML_REPORT_VARIABLES,
    first_lines,
    first_reports,
    other_errors_reader,
    remove_earlier_xml_reports,
    text_log_check,
    xml_report_file,
    xml_report_reader,
)
from panther.plugins.services.services_interface import IServiceManager

if TYPE_CHECKING:
    from panther.config.core.models.experiment import TestConfig
    from panther.config.core.models.global_config import GlobalConfig
    from panther.plugins.environments.execution_environment.execution_environment_interface import (
        IExecutionEnvironment,
    )
    from panther.plugins.plugin_manager import PluginManager

# The line both XML steps write when the report of a process is not complete.
_INCOMPLETE_XML_REPORT = (
    f"{INCOMPLETE_XML}: their leak check did not complete, so their leaks are"
    " not known and no memory-safe verdict is given"
)

# What follows the name of a kind of leak on a line of the text log's LEAK
# SUMMARY when that kind lost at least one block, as a grep pattern. A lost
# malloc(0) is '0 bytes in 1 blocks', and is a leak. A leak check the program
# requests also writes how much each number changed: '0 (+0) bytes in 1 (+1)
# blocks' is a leak, and '0 (-16) bytes in 0 (-1) blocks' is one that is gone.
_BLOCKS_LOST = r" lost: \([1-9]\|0 .*bytes in [1-9]\)"

# What precedes the name of a kind of leak in a loss record of at least one
# block, as a grep pattern: 'in 1 blocks are ', 'in 1,000 blocks are ' or, from
# a leak check the program requests, 'in 1 (+1) blocks are '.
_LOSS_RECORD = "in [1-9][^b]*blocks are "

# The <kind> lines of the records of blocks that are lost, as a grep pattern.
_XML_LEAK_KINDS = "\\|".join(
    f"<kind>Leak_{kind}</kind>"
    for kind in ("DefinitelyLost", "IndirectlyLost", "PossiblyLost")
)

# What the summary's XML leak section adds when leak_check is 'no':
# valgrind sets the full leak check itself when it writes XML.
_XML_CHECKS_LEAKS_ANYWAY = (
    "leak_check: 'no' has no effect with XML output: Valgrind ran the full leak check"
)

# What another process writes first in the text log: the preamble or, after a
# fork, which leaves the preamble out, an error or this heading.
_AWK_FIRST_LINE = "/^(Memcheck, a memory error detector|HEAP SUMMARY:)/"

# The kinds of an XML report that are not of an error of another kind: those a
# category counts, the leak records and the errors of file descriptors
# (--track-fds). A SyscallParam is in a category when its text says so. The last
# four are heuristics of the leak check, which a later Valgrind names in <kind>
# lines outside any error.
_FILE_DESCRIPTOR_KINDS = ("FdBadClose", "FdNotClosed", "FdBadUse")
_FD_KIND_NAMES = "\\|".join(_FILE_DESCRIPTOR_KINDS)
_NOT_OF_ANOTHER_KIND = "\\|".join(
    (
        "InvalidRead",
        "InvalidWrite",
        "InvalidFree",
        "MismatchedFree",
        "UninitCondition",
        "UninitValue",
        "Leak_[^<]*",
        *_FILE_DESCRIPTOR_KINDS,
        "stdstring",
        "length64",
        "newarray",
        "multipleinheritance",
    )
)

# A sed script that drops the kind and the text of each system call that was
# given bytes nobody set, and keeps those of one given an address that is not
# valid. Valgrind writes the text on the line after the kind.
_DROP_UNSET_SYSCALL_BYTES = """/<kind>SyscallParam<.kind>/{
$!N
/uninitialised byte/d
}"""


def _grade_other_errors(summary_file: str) -> str:
    """Return the branch of the grade for errors of a kind no category counts.

    Args:
        summary_file: Path to the summary file to generate

    Returns:
        str: The shell lines, an elif between the medium and the low grade
    """
    return f"""    elif [ "$other_errors" -gt 0 ]; then
        echo "⚠ MEDIUM: $other_errors errors of other kinds found" >> {summary_file}
        echo "   Read their reports in the Memcheck output file" >> {summary_file}
"""


def _describe_other_accesses(summary_file: str) -> str:
    """Return the branches of the access section for errors of other kinds.

    They are for a run without an invalid read or write. A bad jump is named.
    Some of the other kinds are about an address that is not valid, so beside
    them, when no free is invalid, the section only rules out a read or write.

    Args:
        summary_file: Path to the summary file to generate

    Returns:
        str: The shell lines, two elif before the line that says none
    """
    return f"""    elif [ "$jumps" -gt 0 ]; then
        echo "Jump to an invalid address detected - critical errors found" >> {summary_file}
    elif [ "$other_errors" -gt 0 ] && [ "$free_errors" -eq 0 ]; then
        echo "${{may_miss:-No invalid read or write detected}}" >> {summary_file}
"""


@register_plugin(
    plugin_type=PluginType.EXECUTION_ENVIRONMENT,
    name="memcheck",
    version="1.0.0",
    description="Valgrind Memcheck memory error detection environment",
    author="PANTHER Team",
    capabilities=[
        "memory_error_detection",
        "leak_detection",
        "invalid_access_detection",
    ],
    external_dependencies=["valgrind>=3.15"],
    runtime_mode="debug",  # Set to debug mode for comprehensive error detection
)
class MemcheckEnvironment(BaseExecutionEnvironment):
    """Memory error detection execution environment using Valgrind Memcheck.

    This environment uses shared command generation utilities to eliminate
    code duplication while providing comprehensive memory error detection.
    """

    def __init__(
        self,
        env_config_to_test: MemcheckConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ):
        """Initialize the Memcheck environment."""
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )

        self.target_platform = target_platform

    def _setup_plugin_specific_environment(
        self, services_managers: List[IServiceManager], timestamp: str
    ):
        """Set up Valgrind Memcheck memory error detection for services using shared utilities.

        Args:
            services_managers: List of service managers to potentially modify
            timestamp: Timestamp for this execution (used for file naming)
        """
        for service in services_managers:
            # Create command builder using shared utilities
            command_builder = create_execution_environment_builder(
                service=service,
                environment_name="memcheck",
                timestamp=timestamp,
                register_output_callback=self.register_output_file,
                logger=self.logger,
            )

            # Register output files and get their paths
            memcheck_output_file = command_builder.register_output_file(
                file_type="memcheck_log",
                extension="log",
                description="Memcheck memory error detection log",
            )

            memcheck_summary_file = command_builder.register_output_file(
                file_type="memcheck_summary",
                extension="txt",
                description="Memcheck analysis summary",
            )

            # Valgrind runs the service. When the image has no valgrind, the
            # entrypoint finds no wrapper binary, logs a WARNING and runs the
            # service unwrapped.
            command_builder.add_wrapper_command(
                description=f"Setup Memcheck wrapper for {command_builder.service_name}",
                is_critical=False,
                main_command_wrapper=self.to_command(output_file=memcheck_output_file),
                setup_commands=(
                    [
                        remove_earlier_xml_reports(
                            memcheck_output_file,
                            f"/app/logs/{command_builder.service_name}_exec_env_setup.log",
                        )
                    ]
                    if self._get_config_value("output_format") == "xml"
                    else None
                ),
            )

            # Add comprehensive post-processing for memory error analysis
            self._add_memcheck_analysis_commands(
                command_builder, memcheck_output_file, memcheck_summary_file
            )

            # Build and apply all commands to the service
            results = command_builder.build_and_apply(self.modify_service_commands)

            self.logger.info(
                "Successfully configured Memcheck for service %s",
                command_builder.service_name,
            )
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "Applied modifications: %s", masked_command_text(results)
                )

    def _build_memcheck_command(self, output_file: str) -> str:
        """Build the Memcheck command with configured options.

        Args:
            output_file: Path to write Memcheck output

        Returns:
            str: Complete Memcheck command
        """
        command_parts = ["valgrind", "--tool=memcheck"]

        # Add output file
        command_parts.extend([f"--log-file={output_file}"])

        # Set output format
        output_format = self._get_config_value("output_format")
        if output_format == "xml":
            xml_file = xml_report_file(output_file, "%p")
            command_parts.extend(("--xml=yes", f"--xml-file={xml_file}"))
            xml_user_comment = self._get_config_value("xml_user_comment")
            if xml_user_comment:
                command_parts.append(f"--xml-user-comment={xml_user_comment}")

        # Leak checking options using helper
        leak_check = self._get_config_value("leak_check", "full")
        command_parts.append(f"--leak-check={leak_check}")

        leak_resolution = self._get_config_value("leak_resolution", "high")
        command_parts.append(f"--leak-resolution={leak_resolution}")

        show_leak_kinds = self._get_config_value("show_leak_kinds", "all")
        command_parts.append(f"--show-leak-kinds={show_leak_kinds}")

        errors_for_leak_kinds = self._get_config_value("errors_for_leak_kinds", "all")
        command_parts.append(f"--errors-for-leak-kinds={errors_for_leak_kinds}")

        leak_check_heuristics = self._get_config_value("leak_check_heuristics", "all")
        command_parts.append(f"--leak-check-heuristics={leak_check_heuristics}")

        if show_reachable := self._get_config_value("show_reachable"):
            command_parts.append(f"--show-reachable={show_reachable}")

        if show_possibly_lost := self._get_config_value("show_possibly_lost"):
            command_parts.append(f"--show-possibly-lost={show_possibly_lost}")

        if self._get_config_value("xtree_leak"):
            command_parts.append("--xtree-leak=yes")
            xtree_leak_file = self._get_config_value(
                "xtree_leak_file", "xtree_leak.kcg"
            )
            command_parts.append(f"--xtree-leak-file={xtree_leak_file}")

        # Error detection options
        undef_value_errors = self._get_config_value("undef_value_errors", True)
        if not undef_value_errors:
            command_parts.append("--undef-value-errors=no")

        track_origins = self._get_config_value("track_origins")
        if track_origins:
            command_parts.append("--track-origins=yes")

        partial_loads_ok = self._get_config_value("partial_loads_ok", True)
        if not partial_loads_ok:
            command_parts.append("--partial-loads-ok=no")

        expensive_definedness_checks = self._get_config_value(
            "expensive_definedness_checks", "auto"
        )
        command_parts.append(
            f"--expensive-definedness-checks={expensive_definedness_checks}"
        )

        keep_stacktraces = self._get_config_value("keep_stacktraces", "alloc-and-free")
        command_parts.append(f"--keep-stacktraces={keep_stacktraces}")

        # Memory management options
        freelist_vol = self._get_config_value("freelist_vol", 20000000)
        command_parts.append(f"--freelist-vol={freelist_vol}")

        freelist_big_blocks = self._get_config_value("freelist_big_blocks", 1000000)
        command_parts.append(f"--freelist-big-blocks={freelist_big_blocks}")

        # Special handling options
        workaround_gcc296_bugs = self._get_config_value("workaround_gcc296_bugs")
        if workaround_gcc296_bugs:
            command_parts.append("--workaround-gcc296-bugs=yes")

        ignore_range_below_sp = self._get_config_value("ignore_range_below_sp")
        if ignore_range_below_sp:
            command_parts.append(f"--ignore-range-below-sp={ignore_range_below_sp}")

        show_mismatched_frees = self._get_config_value("show_mismatched_frees", True)
        if not show_mismatched_frees:
            command_parts.append("--show-mismatched-frees=no")

        show_realloc_size_zero = self._get_config_value("show_realloc_size_zero", True)
        if not show_realloc_size_zero:
            command_parts.append("--show-realloc-size-zero=no")

        ignore_ranges = self._get_config_value("ignore_ranges")
        if ignore_ranges:
            command_parts.append(f"--ignore-ranges={ignore_ranges}")

        # Fill options
        malloc_fill = self._get_config_value("malloc_fill")
        if malloc_fill:
            command_parts.append(f"--malloc-fill={malloc_fill}")

        free_fill = self._get_config_value("free_fill")
        if free_fill:
            command_parts.append(f"--free-fill={free_fill}")

        suppression_file = self._get_config_value("suppression_file")
        if suppression_file:
            command_parts.append(f"--suppressions={suppression_file}")

        generate_suppressions = self._get_config_value("generate_suppressions")
        if generate_suppressions:
            command_parts.append("--gen-suppressions=all")

        additional_parameters = self._get_config_value("additional_parameters")
        if additional_parameters:
            command_parts.extend(additional_parameters)

        # The wrapper runs through a shell: quote each option so a value with a
        # space or a shell character stays one argument. The binary stays bare,
        # since the entrypoint checks the wrapper's first word.
        return " ".join(command_parts[:1] + [shlex.quote(p) for p in command_parts[1:]])

    def _add_memcheck_analysis_commands(
        self, command_builder, memcheck_output_file: str, summary_file: str
    ):
        """Add comprehensive Memcheck analysis post-processing commands.

        With output_format xml the steps read the XML files the wrapper names
        (--xml-file), one for each process; otherwise they read the text log.

        The text log's leaks are counted from its LEAK SUMMARY, which Valgrind
        writes at every leak_check except 'no', when a block is still on the
        heap at exit, unless -q is given. The number is one for each line of a
        LEAK SUMMARY that holds a block. A log holds one LEAK SUMMARY for each
        process and for each leak check the program requests, and a block lost
        in two of them counts twice. When no such line of a kind (definitely or
        indirectly lost, or else possibly lost) holds a block, as under -q or in
        a log that was cut short, the number is of that kind's loss records. The
        XML step always counts loss records. The summary lists the LEAK SUMMARY
        lines that hold a block, then the loss records of the kinds counted from
        their records, at most 15 of each. A list that is cut says how many
        lines it leaves out. The detailed leak step lists the loss records and
        the LEAK SUMMARY lines that hold a block.

        Both text steps leave out what a process writes after its first
        closing line ('ERROR SUMMARY: N errors from M contexts'), where -s
        makes valgrind list each error again; anything else after that line is
        another process's that has the same number. The summary writes its
        memory-safe line, and the detailed step 'No memory leaks found', only
        when every process in the log has a closing line, none that counts an
        error, and a leak result from its exit. In place of those lines they
        give the reasons: for each process, what is missing, or valgrind's own
        closing line. 'No memory leaks detected' needs no closing line that
        counts 0 errors, and 'No invalid memory access detected' and 'No
        uninitialized value usage detected' need no leak result either: a
        closing line for every process is enough, unless valgrind stopped
        reporting the errors of one at its limit. The summary gives the
        reasons once, in its last section, beside a grade too, and its other
        sections point there; the detailed leak step gives them in place of
        'No memory leaks found', but not beside a leak it lists. They name at
        most five processes, those that lack a closing line or a leak result
        or are at the limit before the others. A log that cannot be read, or
        that awk fails on, is reported as such, with no counts. As root,
        test -r passes whatever the file's mode.

        An error of a kind none of the four categories holds has a number of
        its own, is in the total and is graded medium, but for a jump to an
        invalid address, which is graded as an invalid read is. The log names
        no kinds, so other_errors_reader counts them. Where it cannot tell
        their number the last section says in how many processes it can be
        higher. The errors of file descriptors are in the total and have a line
        there without a grade, and so has the memory still in use at the end,
        which is no error. Without a leak check, as at leak_check 'no', that
        line gives the size from the HEAP SUMMARY and says that a leak is not
        ruled out. A log without any of these gets none of their lines. When a
        run has errors of other kinds and no invalid free, the section on
        invalid accesses rules out an invalid read or write only: some of these
        kinds are about an address that is not valid.

        Args:
            command_builder: The command builder to add commands to
            memcheck_output_file: Path to the Memcheck output file
            summary_file: Path to the summary file to generate
        """
        service_name = command_builder.service_name

        # Under --xml=yes valgrind writes its error reports to '<log>.<pid>.xml' (the
        # --xml-file _build_memcheck_command passes) and leaves the text log empty.
        # The text log is still created, so it gates each step in both formats.
        xml_output = self._get_config_value("output_format") == "xml"
        # The text log as each count and listing of the text steps reads it.
        reports = first_reports(memcheck_output_file, _AWK_FIRST_LINE)

        if xml_output:
            analysis_command = self._xml_analysis_command(
                service_name,
                memcheck_output_file,
                summary_file,
                self._get_config_value("leak_check"),
            )
        else:
            # What the summary lists, at most 15 or 20 lines of each
            leak_summary_lines = f"{reports} | grep '\\(definitely\\|indirectly\\|possibly\\){_BLOCKS_LOST}'"
            loss_records = f'{reports} | grep "{_LOSS_RECORD}\\($record_kinds\\) lost"'
            invalid_accesses = (
                f"{reports} | grep -B 2 -A 3 'Invalid read\\|Invalid write'"
            )
            analysis_command = f"""
echo "=== Memcheck Memory Error Analysis for {service_name} ===" > {summary_file}
echo "Generated at: $(date)" >> {summary_file}
echo "Memcheck output file: {memcheck_output_file}" >> {summary_file}
echo "" >> {summary_file}

{text_log_check(memcheck_output_file, _AWK_FIRST_LINE, checks_leaks=True, see=SEE_THE_REASON)}
{other_errors_reader(memcheck_output_file, _AWK_FIRST_LINE, self._counted_leak_kinds())}

# Check if Memcheck output exists and can be read
if [ -f "{memcheck_output_file}" ] && [ ! -r "{memcheck_output_file}" ]; then
    echo "Memcheck output file cannot be read - analysis cannot be performed" >> {summary_file}
elif [ -f "{memcheck_output_file}" ] && [ "$awk_status" != 0 ]; then
    echo "The Memcheck output file could not be analysed: awk failed on it" >> {summary_file}
elif [ -f "{memcheck_output_file}" ]; then
    # An uninitialised value or byte counts by the header of its error. The
    # leaks are one for each line of a LEAK SUMMARY that holds a block. A log
    # holds one LEAK SUMMARY for each process and for each leak check the
    # program requests, and a block lost in two of them counts twice. The loss
    # records of a kind count when no such line of that kind holds a block, and
    # record_kinds then names that kind. Every read of the log leaves out what
    # a process writes after its closing line, where -s repeats each error
    record_kinds=""
    uninit_errors=$({reports} | grep -c "Conditional jump or move depends on uninitialised value\\|Use of uninitialised value\\|Syscall param .* uninitialised byte\\|Uninitialised byte(s) found during client check" || true)
    leak_errors=$({reports} | grep -c "\\(definitely\\|indirectly\\){_BLOCKS_LOST}" || true)
    if [ "$leak_errors" = 0 ]; then
        leak_errors=$({reports} | grep -c "{_LOSS_RECORD}\\(definitely\\|indirectly\\) lost" || true)
        record_kinds="definitely\\|indirectly"
    fi
    possible_leaks=$({reports} | grep -c "possibly{_BLOCKS_LOST}" || true)
    if [ "$possible_leaks" = 0 ]; then
        possible_leaks=$({reports} | grep -c "{_LOSS_RECORD}possibly lost" || true)
        record_kinds="${{record_kinds:+$record_kinds\\|}}possibly"
    fi

    echo "=== Memory Error Summary ===" >> {summary_file}

    # Count different types of errors
    echo "Invalid read/write operations:" >> {summary_file}
    echo "$({reports} | grep -c "Invalid read\\|Invalid write" || true)" >> {summary_file}

    echo "Use of uninitialized values:" >> {summary_file}
    echo "$uninit_errors" >> {summary_file}

    echo "Memory leaks detected:" >> {summary_file}
    echo "$((leak_errors + possible_leaks))" >> {summary_file}

    echo "Invalid free operations:" >> {summary_file}
    free_errors=$({reports} | grep -c "Invalid free\\|Mismatched free" || true)
    echo "$free_errors" >> {summary_file}

    # A log without an error of another kind reads as if they were not counted
    if [ "$other_errors" -gt 0 ]; then
        echo "Errors of other kinds:" >> {summary_file}
        echo "$other_errors" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Memory leak details
    echo "=== Memory Leak Analysis ===" >> {summary_file}
    if {reports} | grep -q "\\(definitely\\|indirectly\\|possibly\\){_BLOCKS_LOST}"; then
        echo "Leak summary found:" >> {summary_file}
{first_lines(leak_summary_lines, 15, summary_file, "log")}
    fi
    if [ -n "$record_kinds" ] && {reports} | grep -q "{_LOSS_RECORD}\\($record_kinds\\) lost"; then
        echo "Loss records found, not counted by any LEAK SUMMARY:" >> {summary_file}
{first_lines(loss_records, 15, summary_file, "log")}
    fi
    if [ "$((leak_errors + possible_leaks))" -eq 0 ]; then
        echo "${{leaks_unknown:-No memory leaks detected}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Invalid access analysis
    echo "=== Invalid Memory Access Analysis ===" >> {summary_file}
    if {reports} | grep -q "Invalid read\\|Invalid write"; then
        echo "Invalid memory access detected - critical errors found" >> {summary_file}
{first_lines(invalid_accesses, 20, summary_file, "log")}
{_describe_other_accesses(summary_file)}    else
        echo "${{may_miss:-No invalid memory access detected}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Uninitialized value usage
    echo "=== Uninitialized Value Usage ===" >> {summary_file}
    if [ "$uninit_errors" -gt 0 ]; then
        echo "Uninitialized value usage detected" >> {summary_file}
        echo "Total uninitialized value issues: $uninit_errors" >> {summary_file}
    else
        echo "${{may_miss:-No uninitialized value usage detected}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Error severity assessment
    echo "=== Error Severity Assessment ===" >> {summary_file}

    # Count critical errors
    critical_errors=$({reports} | grep -c "Invalid read\\|Invalid write\\|Invalid free\\|Mismatched free" || true)

    total_errors=$((critical_errors + leak_errors + possible_leaks + uninit_errors + other_errors + fd_errors))

    # A bad jump is an error of another kind, and as critical as a bad read
    critical_errors=$((critical_errors + jumps))

    if [ "$critical_errors" -gt 0 ]; then
        echo "🚨 CRITICAL: $critical_errors memory corruption errors found" >> {summary_file}
        echo "   These indicate serious bugs that can cause crashes or security issues" >> {summary_file}
    elif [ "$leak_errors" -gt 0 ]; then
        echo "⚠ HIGH: $leak_errors definite or indirect memory leaks found" >> {summary_file}
        echo "   Memory is not being properly freed" >> {summary_file}
    elif [ "$possible_leaks" -gt 0 ]; then
        echo "⚠ MEDIUM: $possible_leaks possible memory leaks found" >> {summary_file}
        echo "   Review code to ensure proper memory management" >> {summary_file}
{_grade_other_errors(summary_file)}    elif [ "$uninit_errors" -gt 0 ]; then
        echo "⚠ LOW: $uninit_errors uninitialized value issues found" >> {summary_file}
        echo "   Variables may not be properly initialized" >> {summary_file}
    elif [ -z "$not_shown" ]; then
        echo "✓ No memory errors detected - program appears memory-safe" >> {summary_file}
    fi
    # Say beside a grade too what the log does not show
    [ -z "$not_shown" ] || echo "$not_shown" >> {summary_file}
    if [ "$unsure" -gt 0 ]; then
        echo "The number of errors of other kinds can be higher: Valgrind closed $unsure process(es) with more errors than the log lists under the same process number. A forked child is closed with the errors of its parent too, and a leak record can count without being listed" >> {summary_file}
    fi
    if [ "$fd_errors" -gt 0 ]; then
        echo "Not graded as memory errors: $fd_errors file descriptor error(s)" >> {summary_file}
    fi
    if [ "$in_use" -gt 0 ]; then
        echo "Not graded: memory still in use at the end ($in_use process(es) with still reachable blocks)" >> {summary_file}
    fi
    if [ -n "$unchecked" ]; then
        echo "Not graded: memory still in use at the end ($unchecked without a leak check): it is not known whether it leaked" >> {summary_file}
    fi

    echo "" >> {summary_file}
    echo "Total issues found: $total_errors" >> {summary_file}

else
    echo "Memcheck output file not found - analysis cannot be performed" >> {summary_file}
    echo "This may indicate Valgrind/Memcheck was not available or failed to run" >> {summary_file}
fi
unset uninit_errors leak_errors possible_leaks critical_errors total_errors
unset awk_status not_shown may_miss leaks_unknown record_kinds
unset other_errors jumps fd_errors unsure in_use unchecked free_errors
unset listed unlisted

echo "" >> {summary_file}
echo "Analysis complete. For detailed information, examine the full Memcheck log." >> {summary_file}
"""

        command_builder.add_post_processing(
            input_file=memcheck_output_file,
            output_file=summary_file,
            processing_command=analysis_command.strip(),
            description="Memcheck memory error analysis and summary generation",
            file_type="memcheck_summary",
        )

        # Add detailed leak analysis if configured for full leak checking
        leak_check = self._get_config_value("leak_check", "full")
        if leak_check in ["yes", "full"]:
            leak_detail_file = command_builder.register_output_file(
                file_type="memcheck_leaks",
                extension="detailed.txt",
                description="Detailed Memcheck leak analysis",
            )

            if xml_output:
                leak_command = self._xml_leak_command(
                    service_name, memcheck_output_file, leak_detail_file
                )
            else:
                leak_command = f"""
echo "=== Detailed Memory Leak Analysis for {service_name} ===" > {leak_detail_file}
echo "" >> {leak_detail_file}

{text_log_check(memcheck_output_file, _AWK_FIRST_LINE, checks_leaks=True, see=SEE_THE_REASON)}
if [ -f "{memcheck_output_file}" ] && [ ! -r "{memcheck_output_file}" ]; then
    echo "Memcheck output file cannot be read for detailed leak analysis" >> {leak_detail_file}
elif [ -f "{memcheck_output_file}" ] && [ "$awk_status" != 0 ]; then
    echo "The Memcheck output file could not be analysed for detailed leak analysis: awk failed on it" >> {leak_detail_file}
elif [ -f "{memcheck_output_file}" ]; then
    echo "=== All Detected Memory Leaks ===" >> {leak_detail_file}
    {reports} | grep -A 20 "{_LOSS_RECORD}\\(definitely\\|indirectly\\|possibly\\) lost\\|\\(definitely\\|indirectly\\|possibly\\){_BLOCKS_LOST}" >> {leak_detail_file} 2>/dev/null || echo "${{not_shown:-No memory leaks found}}" >> {leak_detail_file}

    echo "" >> {leak_detail_file}
    echo "=== Leak Stack Traces ===" >> {leak_detail_file}
    {reports} | grep -A 15 "{_LOSS_RECORD}definitely lost" >> {leak_detail_file} 2>/dev/null || echo "No definite leak stack traces found" >> {leak_detail_file}
else
    echo "Memcheck output file not found for detailed leak analysis" >> {leak_detail_file}
fi
step_status=$?
unset awk_status not_shown may_miss leaks_unknown
# End with the status of the branch above: the command builder writes its
# failure line when the last write of that branch failed
if [ "$step_status" = 0 ]; then
    unset step_status
else
    unset step_status
    false
fi
"""

            command_builder.add_post_processing(
                input_file=memcheck_output_file,
                output_file=leak_detail_file,
                processing_command=leak_command.strip(),
                description="Detailed Memcheck leak analysis",
                file_type="memcheck_leaks",
            )

    def _counted_leak_kinds(self) -> str:
        """Return the value valgrind gets for --errors-for-leak-kinds.

        Of an option that is given twice valgrind takes the last.

        Returns:
            str: The kinds of leak valgrind counts as errors, with commas
        """
        option = "--errors-for-leak-kinds="
        kinds: str = self._get_config_value("errors_for_leak_kinds", "all")
        for parameter in self._get_config_value("additional_parameters") or []:
            if parameter.startswith(option):
                kinds = parameter[len(option) :]
        return kinds

    @staticmethod
    def _xml_analysis_command(
        service_name: str, log_file: str, summary_file: str, leak_check: str
    ) -> str:
        """Return the summary step that reads Valgrind's XML output.

        Each <error> in the XML holds one <kind> line, so the step counts the
        errors by kind. Its sections are the text-log step's. Every kind it
        counts in a category is graded: an invalid free (MismatchedFree
        included) is graded critical, and still-reachable blocks are neither
        leaks nor listed with them. A SyscallParam is a use of an uninitialized
        value when its text says so. The errors of the kinds no category holds
        have a number of their own, with the names of the kinds, and are graded
        medium, but for an InvalidJump, which is graded as an InvalidRead is.
        The errors of file descriptors and the still-reachable records have a
        line in the last section and no grade. A report without any of these
        gets none of their lines. The section on invalid accesses reads as the
        text-log step's. The total counts every complete kind line, and a run
        with any error is not called memory-safe. A list that is cut at 15 or 20
        lines says how many it leaves out. Every count, listing and check reads
        one copy of the reports that leaves out each preamble's <usercomment>,
        except, for a comment of several lines in which a line other than the
        last closes the tag, the lines after that one (see xml_report_reader).

        Valgrind writes one report for each process of the program, and
        '</valgrindoutput>' last in each, after the records of its exit-time
        leak check and the suppression counts. A report whose last non-blank
        line is anything else is incomplete (see xml_report_reader): the file is
        empty, or valgrind stopped writing before the end, for example when it
        was killed with SIGKILL, before or during the leak check, or another
        program took the place of the process. A FINISHED status does not make a
        report complete: valgrind writes it before the leak check, also when the
        program dies of a signal such as SIGTERM. A process that dies of such a
        signal still gets its whole report. With an incomplete report the step
        names the process, keeps the counts and the grades of the errors of all
        processes, and leaves out the leak records of the incomplete one, from
        the total too. It then gives no memory-safe verdict, and gives a leak
        count, listing and grade only when a process that finished has lost a
        block. The sections on invalid accesses and uninitialized values then
        point to the last section, where they would say that none was detected.
        A process that Valgrind ended because it could not create its report is
        named in the same way. When a report exists but cannot be read, the step
        names its process, with no counts. As root, test -r passes whatever the file's mode, so an XML that
        read(2) refuses gives an empty copy and is reported as incomplete. When
        no temporary file can be created for the copy, or the copy cannot be
        written in full or read again, the step says so and gives no counts.

        Valgrind does the full leak check whenever it writes XML, so the leak
        result of a complete report holds at leak_check 'no' too; the step
        then says that the setting had no effect.

        Args:
            service_name: Name of the service the summary is for
            log_file: Path to the text log valgrind writes: the names of its XML
                reports start with it (see xml_report_file)
            summary_file: Path to the summary file to generate
            leak_check: The leak_check setting of the environment

        Returns:
            str: The shell step that writes the summary
        """
        leak_check_note = (
            f'\n        echo "{_XML_CHECKS_LEAKS_ANYWAY}" >> {summary_file}'
            if leak_check == "no"
            else ""
        )
        # What the summary lists, at most 15 or 20 lines of each
        leaks = f"grep -A 3 '{_XML_LEAK_KINDS}' \"$records\" | grep '<text>'"
        invalid_accesses = (
            "grep -A 1 '<kind>InvalidRead</kind>\\|<kind>InvalidWrite</kind>'"
            " \"$records\" | grep '<what>'"
        )
        return f"""
echo "=== Memcheck Memory Error Analysis for {service_name} ===" > {summary_file}
echo "Generated at: $(date)" >> {summary_file}
echo "Memcheck output file: {xml_report_file(log_file, '*')}, one for each process" >> {summary_file}
echo "" >> {summary_file}

{xml_report_reader(log_file, "memcheck")}
if [ "$copy_status" = 0 ]
then
    # Each error holds one kind line: count the errors by kind
    access_errors=$(grep -c "<kind>InvalidRead</kind>\\|<kind>InvalidWrite</kind>" "$records") {COUNTED}
    uninit_errors=$(grep -c "<kind>UninitCondition</kind>\\|<kind>UninitValue</kind>" "$records") {COUNTED}
    # Bytes nobody set that a system call was given: the text is on the next line.
    # In the C locale no byte of that text makes grep read it as binary.
    # Each program of a pipe must have worked: grep ends with 1 for no line
    uninit_params=$(LC_ALL=C grep -A 1 "<kind>SyscallParam</kind>" "$records" | LC_ALL=C grep -c "uninitialised byte"
        [[ "${{PIPESTATUS[*]}}" == [01]" "[01] ]]) || copy_status="not read"
    uninit_errors=$((uninit_errors + uninit_params))
    leak_errors=$(grep -c "<kind>Leak_DefinitelyLost</kind>\\|<kind>Leak_IndirectlyLost</kind>" "$records") {COUNTED}
    possible_leaks=$(grep -c "<kind>Leak_PossiblyLost</kind>" "$records") {COUNTED}
    free_errors=$(grep -c "<kind>InvalidFree</kind>\\|<kind>MismatchedFree</kind>" "$records") {COUNTED}
    critical_errors=$(grep -c "<kind>InvalidRead</kind>\\|<kind>InvalidWrite</kind>\\|<kind>InvalidFree</kind>\\|<kind>MismatchedFree</kind>" "$records") {COUNTED}
    total_errors=$(grep -c "<kind>[^<]*</kind>" "$records") {COUNTED}
    fd_errors=$(grep -c "<kind>\\({_FD_KIND_NAMES}\\)</kind>" "$records") {COUNTED}
    # The name of the kind of each error that no category holds, one on a line
    other_kinds=$(sed '{_DROP_UNSET_SYSCALL_BYTES}' "$records" | LC_ALL=C grep -o "<kind>[^<]*</kind>" | grep -v "<kind>\\({_NOT_OF_ANOTHER_KIND}\\)</kind>" | sed "s/<[^>]*>//g"
        [[ "${{PIPESTATUS[*]}}" == "0 "[01]" "[01]" 0" ]]) || copy_status="not read"
    other_errors=$(echo "$other_kinds" | grep -c ".") {COUNTED}
    # A bad jump is as critical as a bad read
    jumps=$(echo "$other_kinds" | grep -c "^InvalidJump$") {COUNTED}
    critical_errors=$((critical_errors + jumps))
    in_use=$(grep -c "<kind>Leak_StillReachable</kind>" "$records") {COUNTED}
fi
if [ -n "$unreadable" ]; then
    echo "Memcheck XML output file cannot be read (process(es)$unreadable) - analysis cannot be performed" >> {summary_file}
elif [ "$found" -gt 0 ] && [ -z "$records" ]; then
    echo "No temporary file could be created for the Memcheck XML output - analysis cannot be performed" >> {summary_file}
elif [ "$copy_status" = "not read" ]; then
    echo "The temporary copy of the Memcheck XML output could not be read - analysis cannot be performed" >> {summary_file}
elif [ "$found" -gt 0 ] && [ "$copy_status" != 0 ]; then
    echo "The temporary copy of the Memcheck XML output could not be written in full - analysis cannot be performed" >> {summary_file}
elif [ "$found" -gt 0 ]; then
    may_miss=""
    # The leaks are those of the processes that finished. Without one of these,
    # a report that is not complete gives no leak result
    show_leaks=yes
    if [ "$complete" = no ]; then
        may_miss="{SEE_THE_REASON}"
        [ "$((leak_errors + possible_leaks))" -gt 0 ] || show_leaks=no
    fi

    echo "=== Memory Error Summary ===" >> {summary_file}

    echo "Invalid read/write operations:" >> {summary_file}
    echo "$access_errors" >> {summary_file}

    echo "Use of uninitialized values:" >> {summary_file}
    echo "$uninit_errors" >> {summary_file}

    if [ "$show_leaks" = yes ]; then
        echo "Memory leaks detected:" >> {summary_file}
        echo "$((leak_errors + possible_leaks))" >> {summary_file}
    fi

    echo "Invalid free operations:" >> {summary_file}
    echo "$free_errors" >> {summary_file}

    # A report without an error of another kind reads as if they were not counted
    if [ "$other_errors" -gt 0 ]; then
        echo "Errors of other kinds:" >> {summary_file}
        echo "$other_errors" >> {summary_file}
        echo "Of these kinds:" >> {summary_file}
        echo "$other_kinds" | sort | uniq -c | sed "s/^ *//" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Memory leak details
    if [ "$show_leaks" = yes ]; then
        echo "=== Memory Leak Analysis ===" >> {summary_file}
        if [ "$((leak_errors + possible_leaks))" -gt 0 ]; then
            echo "Leak summary found:" >> {summary_file}
{first_lines(leaks, 15, summary_file, "report")}
        else
            echo "No memory leaks detected" >> {summary_file}
        fi{leak_check_note}

        echo "" >> {summary_file}
    fi

    # Invalid access analysis
    echo "=== Invalid Memory Access Analysis ===" >> {summary_file}
    if [ "$access_errors" -gt 0 ]; then
        echo "Invalid memory access detected - critical errors found" >> {summary_file}
{first_lines(invalid_accesses, 20, summary_file, "report")}
{_describe_other_accesses(summary_file)}    else
        echo "${{may_miss:-No invalid memory access detected}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Uninitialized value usage
    echo "=== Uninitialized Value Usage ===" >> {summary_file}
    if [ "$uninit_errors" -gt 0 ]; then
        echo "Uninitialized value usage detected" >> {summary_file}
        echo "Total uninitialized value issues: $uninit_errors" >> {summary_file}
    else
        echo "${{may_miss:-No uninitialized value usage detected}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Error severity assessment
    echo "=== Error Severity Assessment ===" >> {summary_file}

    if [ "$critical_errors" -gt 0 ]; then
        echo "🚨 CRITICAL: $critical_errors memory corruption errors found" >> {summary_file}
        echo "   These indicate serious bugs that can cause crashes or security issues" >> {summary_file}
    elif [ "$leak_errors" -gt 0 ]; then
        echo "⚠ HIGH: $leak_errors definite or indirect memory leaks found" >> {summary_file}
        echo "   Memory is not being properly freed" >> {summary_file}
    elif [ "$possible_leaks" -gt 0 ]; then
        echo "⚠ MEDIUM: $possible_leaks possible memory leaks found" >> {summary_file}
        echo "   Review code to ensure proper memory management" >> {summary_file}
{_grade_other_errors(summary_file)}    elif [ "$uninit_errors" -gt 0 ]; then
        echo "⚠ LOW: $uninit_errors uninitialized value issues found" >> {summary_file}
        echo "   Variables may not be properly initialized" >> {summary_file}
    elif [ "$total_errors" -eq 0 ] && [ "$complete" = yes ]; then
        echo "✓ No memory errors detected - program appears memory-safe" >> {summary_file}
    fi
    if [ "$complete" = no ]; then
        echo "{_INCOMPLETE_XML_REPORT}" >> {summary_file}
    fi
    if [ "$fd_errors" -gt 0 ]; then
        echo "Not graded as memory errors: $fd_errors file descriptor error(s) ({", ".join(_FILE_DESCRIPTOR_KINDS)})" >> {summary_file}
    fi
    if [ "$in_use" -gt 0 ]; then
        echo "Not graded: memory still in use at the end ($in_use leak record(s))" >> {summary_file}
    fi

    echo "" >> {summary_file}
    echo "Total issues found: $total_errors" >> {summary_file}

else
    echo "Memcheck output file not found - analysis cannot be performed" >> {summary_file}
    echo "This may indicate Valgrind/Memcheck was not available or failed to run" >> {summary_file}
fi
# Delete the copy, also a partial one
{DELETE_XML_COPY}
unset {XML_REPORT_VARIABLES}
unset access_errors uninit_errors
unset leak_errors possible_leaks free_errors critical_errors total_errors show_leaks
unset may_miss uninit_params fd_errors other_kinds other_errors jumps in_use
unset listed unlisted

echo "" >> {summary_file}
echo "Analysis complete. For detailed information, examine the full Memcheck log." >> {summary_file}
"""

    @staticmethod
    def _xml_leak_command(
        service_name: str, log_file: str, leak_detail_file: str
    ) -> str:
        """Return the detailed leak step that reads Valgrind's XML output.

        It lists the leak records of each process that finished (see
        _xml_analysis_command), from the copy of the reports xml_report_reader
        makes. When the report of a process is not complete it names the process
        and says that its leaks are not known, and says 'No memory leaks found'
        of no run. For an XML that exists but cannot be read, or when no
        temporary file can be created for the copy or the copy cannot be written
        in full, it says so. It says that it found no leak only when it could
        read the copy. The step ends with status 1 when the last command
        of the branch it took failed, and 0 otherwise, so the failure line the
        command builder adds is written when that command fails, for example
        when the leak file cannot be written.

        Args:
            service_name: Name of the service the analysis is for
            log_file: Path to the text log valgrind writes: the names of its XML
                reports start with it (see xml_report_file)
            leak_detail_file: Path to the detailed leak file to generate

        Returns:
            str: The shell step that writes the detailed leak analysis
        """
        return f"""
echo "=== Detailed Memory Leak Analysis for {service_name} ===" > {leak_detail_file}
echo "" >> {leak_detail_file}

{xml_report_reader(log_file, "memcheck")}
if [ -n "$unreadable" ]; then
    echo "Memcheck XML output file cannot be read (process(es)$unreadable) for detailed leak analysis" >> {leak_detail_file}
elif [ "$found" -gt 0 ] && [ -z "$records" ]; then
    echo "No temporary file could be created for the detailed leak analysis of the Memcheck XML output" >> {leak_detail_file}
elif [ "$found" -gt 0 ] && [ "$copy_status" != 0 ]; then
    echo "The temporary copy of the Memcheck XML output could not be written in full for detailed leak analysis" >> {leak_detail_file}
elif [ "$found" -gt 0 ]; then
    if [ "$complete" = yes ] || grep -q "{_XML_LEAK_KINDS}" "$records"; then
        [ "$complete" = yes ] || echo "{_INCOMPLETE_XML_REPORT}" >> {leak_detail_file}
        echo "=== All Detected Memory Leaks ===" >> {leak_detail_file}
        grep -A 20 "{_XML_LEAK_KINDS}" "$records" >> {leak_detail_file} 2>/dev/null || {{ [ $? = 1 ] && echo "No memory leaks found" >> {leak_detail_file}
        }}

        echo "" >> {leak_detail_file}
        echo "=== Leak Stack Traces ===" >> {leak_detail_file}
        grep -A 15 "<kind>Leak_DefinitelyLost</kind>" "$records" >> {leak_detail_file} 2>/dev/null || {{ [ $? = 1 ] && echo "No definite leak stack traces found" >> {leak_detail_file}
        }}
    else
        echo "{_INCOMPLETE_XML_REPORT}" >> {leak_detail_file}
    fi
else
    echo "Memcheck output file not found for detailed leak analysis" >> {leak_detail_file}
fi
step_status=$?
# Delete the copy, also a partial one
{DELETE_XML_COPY}
unset {XML_REPORT_VARIABLES}
# End with the status of the branch above: the command builder writes its
# failure line when the last write of that branch failed
if [ "$step_status" = 0 ]; then
    unset step_status
else
    unset step_status
    false
fi
"""

    def to_command(self, output_file: Optional[str] = None) -> str:
        """Generate the Memcheck wrapper prefix for the service's command.

        The builder appends ' "$@"'.

        Args:
            output_file: Optional output file path

        Returns:
            str: The valgrind invocation that runs the service under Memcheck
        """
        if output_file is None:
            # Get output_file using dual approach
            output_file_value = self._get_config_value("output_file")
            output_file = output_file_value or "/tmp/memcheck.log"

        return self._build_memcheck_command(output_file)

    def update_environment(
        self,
        execution_environment: List["IExecutionEnvironment"],
        global_config: "GlobalConfig",
        plugin_manager: Optional["PluginManager"],
        services_managers: List[IServiceManager],
        test_config: "TestConfig",
    ) -> None:
        """Update environment for memcheck execution.

        Args:
            execution_environment: Current execution environment
            global_config: Global configuration
            plugin_manager: Plugin manager instance
            services_managers: List of service managers
            test_config: Test configuration
        """
        # Add any memcheck-specific environment updates here
        self.logger.debug("Updated environment for memcheck execution")
        pass
