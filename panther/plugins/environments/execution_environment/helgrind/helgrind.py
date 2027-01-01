"""Helgrind execution environment for thread error detection using Valgrind.

This plugin provides comprehensive thread error detection capabilities including
data race detection, lock order validation, and POSIX threads API misuse detection.
"""

import logging
import shlex
from typing import TYPE_CHECKING, List, Optional, Tuple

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
from panther.plugins.environments.execution_environment.helgrind.config_schema import (
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.valgrind_report import (
    AWK_READ_PREFIX,
    COUNTED,
    DELETE_XML_COPY,
    INCOMPLETE_XML_MAY_MISS_ERRORS,
    SEE_THE_REASON,
    SEE_THE_SUMMARY,
    XML_REPORT_VARIABLES,
    first_lines,
    first_reports,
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

# What another process writes first in the text log: the preamble. A child that
# a fork makes writes none, and no other line marks its start while valgrind
# lists the errors of an earlier process again.
_AWK_FIRST_LINE = "/^Helgrind, a thread error detector/"

# A line of the text log's reports that names a pthread_ function, as a grep
# pattern. The debug lines --verbose adds start with '--' instead: they name
# such functions too ('--1-- REDIR: ... (pthread_mutex_lock)').
_PTHREAD_LINE = "^==.*pthread_"
# The same for the first line of a data race and of a lock order that is not kept.
_RACE_LINE = "^==[^=]*== Possible data race"
_LOCK_ORDER_LINE = "^==[^=]*== Thread #[0-9]*: lock order "

# The first line of a thread API error, as an awk condition on what
# AWK_READ_PREFIX sets: it names its thread, whatever it says of it ('Thread #1:
# Exiting thread still holds 1 lock', "Thread #1's call to sem_wait failed").
# Two such lines are no errors, and only introduce a thread that an error names:
# 'Thread #2 was created' and "Thread #1 is the program's root thread".
_AWK_THREAD_API_ERROR = (
    "text ~ /^Thread #[0-9]/"
    " && text !~ /^Thread #[0-9]+(: lock order | was created| is the )/"
)
# The kinds of error the text steps count, in the order _NAME_THE_COUNTS reads.
_AWK_ERROR_LINES = (
    "text ~ /^Possible data race/",
    "text ~ /^Thread #[0-9]+: lock order /",
    _AWK_THREAD_API_ERROR,
)
# Splits counted, which text_log_check sets.
_NAME_THE_COUNTS = """    races=${counted%% *}
    lock_orders=${counted#* }
    lock_orders=${lock_orders% *}
    api_errors=${counted##* }"""

# How many lines the detailed step lists of the thread API errors, and how many
# pthread_ names the summary does.
_LISTED_API_LINES = 50
_LISTED_NAMES = 10

# Prints each thread API error with the 5 lines after its first, and a line '--'
# where lines are left out between two of them, as grep -A 5 does. The debug
# lines --verbose adds are no part of a report. An error is taken to end at its
# first blank line: when the limit cuts only what follows that line of the last
# error, that is not said. It holds no semicolon and no apostrophe (see
# valgrind_report).
_AWK_LIST_API_ERRORS = rf"""{AWK_READ_PREFIX}
pid == "" {{ next }}
{_AWK_THREAD_API_ERROR} {{
    ++errors
    if (lines && gap && ++lines <= {_LISTED_API_LINES}) print "--"
    gap = 0
    over = 0
    left = 6
    if (lines < {_LISTED_API_LINES}) listed = errors
}}
!left {{
    gap = 1
    next
}}
text !~ /[^ \t\r]/ {{ over = 1 }}
{{
    --left
    if (++lines <= {_LISTED_API_LINES}) print
    else if (!over) inside = 1
}}
END {{
    if (listed < errors) print "Cut at {_LISTED_API_LINES} lines: " listed " of " errors " thread API error(s) are listed, see the full log for the rest"
    else if (inside) print "Cut at {_LISTED_API_LINES} lines, inside the last of " errors " thread API error(s), see the full log for the rest"
}}"""

# The kinds of error Helgrind writes in its XML report, as Valgrind's
# description of that format (docs/internals/xml-output-protocol4.txt) names
# them: a data race, a lock order that is not kept, and misuses of locks and of
# the POSIX threads API. Misc stands for various conditions, for example a
# thread that exits while it holds a lock. Valgrind itself adds the kinds for
# file descriptors, under --track-fds=yes: they are no thread errors.
_RACE_KINDS = ("Race",)
_LOCK_ORDER_KINDS = ("LockOrder",)
_THREAD_API_KINDS = (
    "UnlockUnlocked",
    "UnlockForeign",
    "UnlockBogus",
    "PthAPIerror",
    "Misc",
)
# The kinds the detailed step lists.
_LISTED_KINDS = _RACE_KINDS + _LOCK_ORDER_KINDS + _THREAD_API_KINDS
_FILE_DESCRIPTOR_KINDS = ("FdBadClose", "FdNotClosed", "FdBadUse")


def _kind_lines(kinds: Tuple[str, ...]) -> str:
    """Return the grep pattern of the <kind> line of an error of these kinds."""
    return "\\|".join(f"<kind>{kind}</kind>" for kind in kinds)


def _whole_errors(kinds: Tuple[str, ...]) -> str:
    """Return the awk program that prints each error of these kinds in whole.

    An error that the report of a process ends inside is printed as far as it
    goes, also when the report of another process follows. The program holds no
    semicolon, which the command builder counts to warn of a long command.
    """
    return rf"""/^<\?xml / {{
    if (wanted) printf "%s", record
    inside = 0
    wanted = 0
}}
/<error>/ {{
    record = ""
    inside = 1
    wanted = 0
}}
inside {{ record = record $0 "\n" }}
/<kind>({"|".join(kinds)})<\/kind>/ {{ wanted = 1 }}
/<\/error>/ {{
    if (wanted) printf "%s", record
    inside = 0
    wanted = 0
}}
END {{ if (wanted) printf "%s", record }}"""


def _severity_assessment(summary_file: str) -> str:
    """Return the summary's last section, which grades total_errors.

    Without an error it calls the program thread-safe only when not_shown is
    empty. It writes not_shown beside a grade too.

    Args:
        summary_file: Path to the summary file to generate

    Returns:
        str: The shell lines, indented for the body of an if
    """
    return f"""    # Error severity assessment
    echo "=== Error Severity Assessment ===" >> {summary_file}
    if [ "${{total_errors:-0}}" -eq 0 ] 2>/dev/null; then
        [ -n "$not_shown" ] || echo "✓ No thread errors detected - program appears thread-safe" >> {summary_file}
    elif [ "${{total_errors:-0}}" -le 5 ] 2>/dev/null; then
        echo "⚠ Low severity: ${{total_errors:-0}} potential thread issues found" >> {summary_file}
    elif [ "${{total_errors:-0}}" -le 20 ] 2>/dev/null; then
        echo "⚠ Medium severity: ${{total_errors:-0}} thread issues found" >> {summary_file}
    else
        echo "🚨 High severity: ${{total_errors:-0}} thread issues found - review recommended" >> {summary_file}
    fi
    # Say beside a grade too what the log does not show
    [ -z "$not_shown" ] || echo "$not_shown" >> {summary_file}"""


# Ends a step with the status its last branch left in step_status: the command
# builder writes its failure line when the last write of that branch failed.
_END_WITH_STEP_STATUS = """if [ "$step_status" = 0 ]
then
    unset step_status
else
    unset step_status
    false
fi"""


@register_plugin(
    plugin_type=PluginType.EXECUTION_ENVIRONMENT,
    name="helgrind",
    version="1.0.0",
    description="Valgrind Helgrind thread error detection environment",
    author="PANTHER Team",
    capabilities=[
        "thread_error_detection",
        "race_condition_analysis",
        "deadlock_detection",
    ],
    external_dependencies=["valgrind>=3.15"],
    runtime_mode="debug",  # Set to minimal mode for reduced resource usage
)
class HelgrindEnvironment(BaseExecutionEnvironment):
    """Thread error detection execution environment using Valgrind Helgrind.

    This environment uses shared command generation utilities to eliminate
    code duplication while providing comprehensive thread error detection.
    """

    def __init__(
        self,
        env_config_to_test: HelgrindConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ):
        """Initialize the Helgrind environment."""
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )

        self.target_platform = target_platform

    def _setup_plugin_specific_environment(
        self, services_managers: List[IServiceManager], timestamp: str
    ):
        """Set up Helgrind thread error detection for services using shared utilities.

        Args:
            services_managers: List of service managers to potentially modify
            timestamp: Timestamp for this execution (used for file naming)
        """
        for service in services_managers:
            # Create command builder using shared utilities
            command_builder = create_execution_environment_builder(
                service=service,
                environment_name="helgrind",
                timestamp=timestamp,
                register_output_callback=self.register_output_file,
                logger=self.logger,
            )

            # Register output files and get their paths
            helgrind_output_file = command_builder.register_output_file(
                file_type="helgrind_log",
                extension="log",
                description="Helgrind thread error detection log",
            )

            helgrind_summary_file = command_builder.register_output_file(
                file_type="helgrind_summary",
                extension="txt",
                description="Helgrind analysis summary",
            )

            # Valgrind runs the service. When the image has no valgrind at
            # valgrind_binary, the entrypoint finds no wrapper binary, logs a
            # WARNING and runs the service unwrapped.
            command_builder.add_wrapper_command(
                description=f"Setup Helgrind wrapper for {command_builder.service_name}",
                is_critical=False,
                main_command_wrapper=self.to_command(output_file=helgrind_output_file),
                setup_commands=(
                    [
                        remove_earlier_xml_reports(
                            helgrind_output_file,
                            f"/app/logs/{command_builder.service_name}_exec_env_setup.log",
                        )
                    ]
                    if self._get_config_value("output_format") == "xml"
                    else None
                ),
            )

            # Add comprehensive post-processing for thread error analysis
            self._add_helgrind_analysis_commands(
                command_builder, helgrind_output_file, helgrind_summary_file
            )

            # Build and apply all commands to the service
            results = command_builder.build_and_apply(self.modify_service_commands)

            self.logger.info(
                "Successfully configured Helgrind for service %s",
                command_builder.service_name,
            )
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "Applied modifications: %s", masked_command_text(results)
                )

    def _build_helgrind_command(self, output_file: str) -> str:
        """Build the Helgrind command with configured options.

        Args:
            output_file: Path to write Helgrind output

        Returns:
            str: Complete Helgrind command
        """
        valgrind_binary = self._get_config_value("valgrind_binary", "valgrind")
        self.valgrind_binary = valgrind_binary
        command_parts = [self.valgrind_binary]

        # Specify Helgrind tool
        command_parts.extend(["--tool=helgrind"])

        # Add output file
        command_parts.extend([f"--log-file={output_file}"])

        # Set output format
        output_format = self._get_config_value("output_format")
        if output_format == "xml":
            command_parts.append("--xml=yes")
            command_parts.append(f"--xml-file={xml_report_file(output_file, '%p')}")

        # History level for race detection
        history_level = self._get_config_value("history_level", "full")
        command_parts.append(f"--history-level={history_level}")

        conflict_cache_size = self._get_config_value("conflict_cache_size", 2000000)
        command_parts.append(f"--conflict-cache-size={conflict_cache_size}")

        # Lock order tracking
        track_lockorders = self._get_config_value("track_lockorders")
        if track_lockorders is False:
            command_parts.append("--track-lockorders=no")

        # Stack reference checking
        check_stack_refs = self._get_config_value("check_stack_refs")
        if check_stack_refs is False:
            command_parts.append("--check-stack-refs=no")

        # Thread creation race handling
        ignore_thread_creation = self._get_config_value("ignore_thread_creation")
        if ignore_thread_creation:
            command_parts.append("--ignore-thread-creation=yes")

        # Free-as-write option
        free_is_write = self._get_config_value("free_is_write")
        if free_is_write:
            command_parts.append("--free-is-write=yes")

        suppression_file = self._get_config_value("suppression_file")
        if suppression_file:
            command_parts.append(f"--suppressions={suppression_file}")

        # Additional general Valgrind options
        show_below_main = self._get_config_value("show_below_main")
        if show_below_main:
            command_parts.append("--show-below-main=yes")

        track_fds = self._get_config_value("track_fds")
        if track_fds:
            command_parts.append("--track-fds=yes")

        time_stamp = self._get_config_value("time_stamp")
        if time_stamp:
            command_parts.append("--time-stamp=yes")

        # Verbosity
        verbosity = self._get_config_value("verbosity", 0)
        if verbosity > 0:
            command_parts.extend(["--verbose"] * verbosity)

        additional_parameters = self._get_config_value("additional_parameters")
        if additional_parameters:
            command_parts.extend(additional_parameters)

        # The wrapper runs through a shell: quote each option so a value with a
        # space or a shell character stays one argument. The binary stays bare,
        # since the entrypoint checks the wrapper's first word.
        return " ".join(command_parts[:1] + [shlex.quote(p) for p in command_parts[1:]])

    def _add_helgrind_analysis_commands(
        self, command_builder, helgrind_output_file: str, summary_file: str
    ):
        """Add comprehensive Helgrind analysis post-processing commands.

        With output_format xml the steps read the XML files the wrapper names
        (--xml-file), one for each process; otherwise they read the text log.

        The text steps write that they found no error of a kind only for a
        complete log, one in which every process has valgrind's closing line
        ('ERROR SUMMARY: N errors from M contexts'), that holds none.
        Otherwise they point there to the summary's last section. That section
        says, for each process, what is missing, or shows a closing line that
        counts errors, beside a grade too; the detailed step says the same in
        its last section. The summary calls the program thread-safe, and the
        detailed step writes 'No thread API issues found', only when that
        leaves nothing to say: valgrind may write an error in words the steps
        do not know. When valgrind stopped reporting the errors of a process
        at its limit, the steps say so and take no kind of error for absent.
        They name at most five processes, those without a closing line first
        and then those at the limit.

        The steps count and list each error once: like Memcheck's, they leave
        out what a process writes after its first closing line, where one
        --verbose, Helgrind's default here, makes valgrind list each error
        again. An error counts by its first line, as a data race, a lock order
        violation or a thread API error, and the grade is of the sum of the
        three. Valgrind's own count is not added. The debug lines that --verbose
        adds ('--pid-- ...') name pthread_ functions too, and are no thread API
        issue and no use of a primitive. The summary's lists of races, of lock
        orders and of pthread_ names say how many lines they leave out, and the
        detailed list of thread API errors how many it lists, or that the limit
        cuts the last one. A log that cannot be read, or that awk fails on, is
        reported as such, with no counts. As root, test -r passes whatever the
        file's mode.

        Args:
            command_builder: The command builder to add commands to
            helgrind_output_file: Path to the Helgrind output file
            summary_file: Path to the summary file to generate
        """
        service_name = command_builder.service_name

        # Under --xml=yes valgrind writes its error reports to '<log>.<pid>.xml' (the
        # --xml-file _build_helgrind_command passes). The text log holds no error
        # report then, only what --verbose adds. It is still created, so it gates
        # each step in both formats.
        xml_output = self._get_config_value("output_format") == "xml"
        # The text log as the listings of the text steps read it.
        reports = first_reports(helgrind_output_file, _AWK_FIRST_LINE)

        # Generate comprehensive Helgrind analysis
        if xml_output:
            analysis_command = self._xml_analysis_command(
                service_name, helgrind_output_file, summary_file
            )
        else:
            # What the summary lists, at most 20 and 15 lines
            listed_races = f'echo "$shown" | grep -A 5 "{_RACE_LINE}"'
            listed_lock_orders = f'echo "$shown" | grep -B 2 -A 3 "{_LOCK_ORDER_LINE}"'
            analysis_command = f"""
echo "=== Helgrind Thread Error Analysis for {service_name} ===" > {summary_file}
echo "Generated at: $(date)" >> {summary_file}
echo "Helgrind output file: {helgrind_output_file}" >> {summary_file}
echo "" >> {summary_file}

{text_log_check(helgrind_output_file, _AWK_FIRST_LINE, checks_leaks=False, see=SEE_THE_REASON, error_lines=_AWK_ERROR_LINES)}

# Check if Helgrind output exists and can be read
if [ -f "{helgrind_output_file}" ] && [ ! -r "{helgrind_output_file}" ]; then
    echo "Helgrind output file cannot be read - analysis cannot be performed" >> {summary_file}
elif [ -f "{helgrind_output_file}" ] && [ "$awk_status" != 0 ]; then
    echo "The Helgrind output file could not be analysed: awk failed on it" >> {summary_file}
elif [ -f "{helgrind_output_file}" ]; then
{_NAME_THE_COUNTS}
    # The errors the grade counts
    total_errors=$((races + lock_orders + api_errors))
    # The lines the sections below read, each error once. One pass, for them all
    shown=""
    if grep -q "Possible data race\\|Thread #[0-9]" {helgrind_output_file}; then
        shown=$({reports} | grep -B 2 -A 5 "Possible data race\\|Thread #[0-9]\\|pthread_")
    fi

    echo "=== Thread Error Summary ===" >> {summary_file}

    # Count different types of errors
    echo "Data race detections:" >> {summary_file}
    echo "$races" >> {summary_file}

    echo "Lock order violations:" >> {summary_file}
    echo "$lock_orders" >> {summary_file}

    echo "Thread API misuse:" >> {summary_file}
    echo "$api_errors" >> {summary_file}

    echo "" >> {summary_file}

    # Race condition details
    echo "=== Data Race Details ===" >> {summary_file}
    if [ "$races" -gt 0 ]; then
        echo "Data races found - see full log for details" >> {summary_file}
{first_lines(listed_races, 20, summary_file, "log")}
    else
        echo "${{may_miss:-No data races detected}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Lock order analysis
    echo "=== Lock Order Analysis ===" >> {summary_file}
    if [ "$lock_orders" -gt 0 ]; then
        echo "Lock order violations found - potential deadlock risks" >> {summary_file}
{first_lines(listed_lock_orders, 15, summary_file, "log")}
    else
        echo "${{may_miss:-No lock order violations detected}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Thread synchronization issues
    echo "=== Thread Synchronization Issues ===" >> {summary_file}
    if echo "$shown" | grep -q "Thread #[0-9]"; then
        echo "Thread count:" >> {summary_file}
        echo "$shown" | grep -o "Thread #[0-9]*" | sort -u | wc -l >> {summary_file} 2>/dev/null

        echo "Synchronization primitives used:" >> {summary_file}
        names=$(echo "$shown" | grep "{_PTHREAD_LINE}" | grep -o "pthread_[a-z_]*" | sort | uniq -c)
        if [ -n "$names" ]; then
            echo "$names" | head -{_LISTED_NAMES} >> {summary_file} 2>/dev/null
            unlisted=$(echo "$names" | tail -n +{_LISTED_NAMES + 1} | grep -c "pthread_" || true)
            [ "$unlisted" -eq 0 ] || echo "Not listed here: $unlisted more pthread_ name(s), see the full log" >> {summary_file}
        else
            echo "${{may_miss:-None detected}}" >> {summary_file}
        fi
    else
        echo "${{may_miss:-No detailed thread information available}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

{_severity_assessment(summary_file)}

else
    echo "Helgrind output file not found - analysis cannot be performed" >> {summary_file}
    echo "This may indicate Valgrind/Helgrind was not available or failed to run" >> {summary_file}
fi
unset awk_status not_shown may_miss leaks_unknown counted
unset races lock_orders api_errors total_errors shown names listed unlisted

echo "" >> {summary_file}
echo "Analysis complete. For detailed information, examine the full Helgrind log." >> {summary_file}
"""

        command_builder.add_post_processing(
            input_file=helgrind_output_file,
            output_file=summary_file,
            processing_command=analysis_command.strip(),
            description="Helgrind thread error analysis and summary generation",
            file_type="helgrind_summary",
        )

        # Add detailed race condition analysis if configured
        generate_detailed_analysis = self._get_config_value(
            "generate_detailed_analysis"
        )

        if generate_detailed_analysis:
            detailed_file = command_builder.register_output_file(
                file_type="helgrind_detailed",
                extension="detailed.txt",
                description="Detailed Helgrind race condition analysis",
            )

            if xml_output:
                detailed_command = self._xml_detailed_command(
                    service_name, helgrind_output_file, detailed_file
                )
            else:
                detailed_command = f"""
echo "=== Detailed Helgrind Analysis for {service_name} ===" > {detailed_file}
echo "" >> {detailed_file}

{text_log_check(helgrind_output_file, _AWK_FIRST_LINE, checks_leaks=False, see=SEE_THE_SUMMARY, error_lines=_AWK_ERROR_LINES)}
if [ -f "{helgrind_output_file}" ] && [ ! -r "{helgrind_output_file}" ]
then
    echo "Helgrind output file cannot be read for detailed analysis" >> {detailed_file}
elif [ -f "{helgrind_output_file}" ] && [ "$awk_status" != 0 ]
then
    echo "The Helgrind output file could not be analysed for detailed analysis: awk failed on it" >> {detailed_file}
elif [ -f "{helgrind_output_file}" ]
then
{_NAME_THE_COUNTS}
    # The lines the sections below read, each error once. One pass, for them all
    shown=""
    if [ "$((races + lock_orders + api_errors))" -gt 0 ]
    then
        shown=$({reports} | grep -A 15 "Possible data race\\|Thread #[0-9]")
    fi
    echo "=== All Detected Race Conditions ===" >> {detailed_file}
    if [ "$races" -gt 0 ]
    then
        echo "$shown" | grep -A 10 "{_RACE_LINE}" >> {detailed_file} 2>/dev/null
    else
        echo "${{may_miss:-No race conditions found}}" >> {detailed_file}
    fi

    echo "" >> {detailed_file}
    echo "=== Lock Order Violations ===" >> {detailed_file}
    if [ "$lock_orders" -gt 0 ]
    then
        echo "$shown" | grep -A 15 "{_LOCK_ORDER_LINE}" >> {detailed_file} 2>/dev/null
    else
        echo "${{may_miss:-No lock order violations found}}" >> {detailed_file}
    fi

    echo "" >> {detailed_file}
    echo "=== Thread API Issues ===" >> {detailed_file}
    if [ "$api_errors" -gt 0 ]
    then
        [ -z "$not_shown" ] || echo "$not_shown" >> {detailed_file}
        echo "$shown" | LC_ALL=C awk '{_AWK_LIST_API_ERRORS}' >> {detailed_file} 2>/dev/null
    else
        echo "${{not_shown:-No thread API issues found}}" >> {detailed_file}
    fi
else
    echo "Helgrind output file not found for detailed analysis" >> {detailed_file}
fi
step_status=$?
unset awk_status not_shown may_miss leaks_unknown counted
unset races lock_orders api_errors shown
{_END_WITH_STEP_STATUS}
"""

            command_builder.add_post_processing(
                input_file=helgrind_output_file,
                output_file=detailed_file,
                processing_command=detailed_command.strip(),
                description="detailed Helgrind race condition analysis",
                file_type="helgrind_detailed",
            )

    @staticmethod
    def _xml_analysis_command(
        service_name: str, log_file: str, summary_file: str
    ) -> str:
        """Return the summary step that reads Valgrind's XML output.

        Each <error> in the XML holds one <kind> line, so the step counts the
        errors by kind and lists each kind with its count, one it does not
        know included. The grade counts every <error>, one of a kind the step
        does not know included, but for those of a file descriptor, which are
        no thread errors: the last section names their number, and does not
        call the program thread-safe. The other sections are the text-log
        step's, but for the thread count and the pthread_ names, which the
        kinds replace.

        Valgrind writes one report for each process of the program, and
        '</valgrindoutput>' last in each. A report whose last non-blank line is
        anything else is incomplete (see xml_report_reader). The step then keeps
        the counts and the grade, names the process in the last section and says
        there that an error can be missing; each line that would say that there
        is none points there. It does the same for a process that Valgrind ended
        because it could not create its report. It reports an XML that cannot be
        read, or that it cannot copy in full or read again (see
        xml_report_reader), as such, with no counts.

        Args:
            service_name: Name of the service the summary is for
            log_file: Path to the text log valgrind writes: the names of its XML
                reports start with it (see xml_report_file)
            summary_file: Path to the summary file to generate

        Returns:
            str: The shell step that writes the summary
        """
        # What the summary lists, at most 20 and 15 lines
        listed_races, listed_lock_orders = (
            f"grep -A 2 '{_kind_lines(kinds)}' \"$records\" | grep '<what>\\|<text>'"
            for kinds in (_RACE_KINDS, _LOCK_ORDER_KINDS)
        )
        return f"""
echo "=== Helgrind Thread Error Analysis for {service_name} ===" > {summary_file}
echo "Generated at: $(date)" >> {summary_file}
echo "Helgrind output file: {xml_report_file(log_file, '*')}, one for each process" >> {summary_file}
echo "" >> {summary_file}

{xml_report_reader(log_file, "helgrind")}
if [ "$copy_status" = 0 ]
then
    # Each error holds one kind line: count the errors by kind
    races=$(grep -c "{_kind_lines(_RACE_KINDS)}" "$records") {COUNTED}
    lock_orders=$(grep -c "{_kind_lines(_LOCK_ORDER_KINDS)}" "$records") {COUNTED}
    api_errors=$(grep -c "{_kind_lines(_THREAD_API_KINDS)}" "$records") {COUNTED}
    fd_errors=$(grep -c "{_kind_lines(_FILE_DESCRIPTOR_KINDS)}" "$records") {COUNTED}
    # The errors the grade counts
    total_errors=$(grep -c "<error>" "$records") {COUNTED}
    total_errors=$((total_errors - fd_errors))
fi
if [ -n "$unreadable" ]; then
    echo "Helgrind XML output file cannot be read (process(es)$unreadable) - analysis cannot be performed" >> {summary_file}
elif [ "$found" -gt 0 ] && [ -z "$records" ]; then
    echo "No temporary file could be created for the Helgrind XML output - analysis cannot be performed" >> {summary_file}
elif [ "$copy_status" = "not read" ]; then
    echo "The temporary copy of the Helgrind XML output could not be read - analysis cannot be performed" >> {summary_file}
elif [ "$found" -gt 0 ] && [ "$copy_status" != 0 ]; then
    echo "The temporary copy of the Helgrind XML output could not be written in full - analysis cannot be performed" >> {summary_file}
elif [ "$found" -gt 0 ]; then
    not_shown=""
    may_miss=""
    if [ "$complete" = no ]; then
        not_shown="{INCOMPLETE_XML_MAY_MISS_ERRORS}"
        may_miss="{SEE_THE_REASON}"
    fi
    if [ "$fd_errors" -gt 0 ]; then
        not_shown="${{not_shown:+$not_shown
}}Not graded as thread errors: $fd_errors file descriptor error(s) ({", ".join(_FILE_DESCRIPTOR_KINDS)})"
    fi

    echo "=== Thread Error Summary ===" >> {summary_file}

    echo "Data race detections:" >> {summary_file}
    echo "$races" >> {summary_file}

    echo "Lock order violations:" >> {summary_file}
    echo "$lock_orders" >> {summary_file}

    echo "Thread API misuse:" >> {summary_file}
    echo "$api_errors" >> {summary_file}

    echo "File descriptor errors:" >> {summary_file}
    echo "$fd_errors" >> {summary_file}

    echo "Errors of other kinds:" >> {summary_file}
    echo "$((total_errors - races - lock_orders - api_errors))" >> {summary_file}

    echo "" >> {summary_file}

    # Race condition details
    echo "=== Data Race Details ===" >> {summary_file}
    if [ "$races" -gt 0 ]; then
        echo "Data races found - see full log for details" >> {summary_file}
{first_lines(listed_races, 20, summary_file, "report")}
    else
        echo "${{may_miss:-No data races detected}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # Lock order analysis
    echo "=== Lock Order Analysis ===" >> {summary_file}
    if [ "$lock_orders" -gt 0 ]; then
        echo "Lock order violations found - potential deadlock risks" >> {summary_file}
{first_lines(listed_lock_orders, 15, summary_file, "report")}
    else
        echo "${{may_miss:-No lock order violations detected}}" >> {summary_file}
    fi

    echo "" >> {summary_file}

    # The kinds of all errors
    echo "=== Thread Synchronization Issues ===" >> {summary_file}
    if grep -q "<kind>[^<]*</kind>" "$records"; then
        echo "Errors by kind:" >> {summary_file}
        grep -o "<kind>[^<]*</kind>" "$records" | sort | uniq -c >> {summary_file} 2>/dev/null
    elif [ $? = 1 ]
    then
        echo "${{may_miss:-No detailed thread information available}}" >> {summary_file}
    else
        echo "The kinds could not be listed: grep failed on the report" >> {summary_file}
    fi

    echo "" >> {summary_file}

{_severity_assessment(summary_file)}

else
    echo "Helgrind output file not found - analysis cannot be performed" >> {summary_file}
    echo "This may indicate Valgrind/Helgrind was not available or failed to run" >> {summary_file}
fi
# Delete the copy, also a partial one
{DELETE_XML_COPY}
unset {XML_REPORT_VARIABLES} not_shown may_miss
unset races lock_orders api_errors fd_errors total_errors listed unlisted

echo "" >> {summary_file}
echo "Analysis complete. For detailed information, examine the full Helgrind log." >> {summary_file}
"""

    @staticmethod
    def _xml_detailed_command(
        service_name: str, log_file: str, detailed_file: str
    ) -> str:
        """Return the detailed step that reads Valgrind's XML output.

        It lists each error in whole, by kind: the data races, the lock order
        violations and the thread API errors. Before them it says how many other
        errors the reports hold, if any, one that a report ends inside before
        its kind included. For a kind no report holds it says so when the report
        of each process is complete, and otherwise points to the summary, which
        says that an error can be missing (see _xml_analysis_command). It ends
        with status 1 when the last command of the branch it took failed, and 0
        otherwise, so the failure line the command builder adds is written when
        that command fails, for example when the file cannot be written.

        Args:
            service_name: Name of the service the analysis is for
            log_file: Path to the text log valgrind writes: the names of its XML
                reports start with it (see xml_report_file)
            detailed_file: Path to the detailed file to generate

        Returns:
            str: The shell step that writes the detailed analysis
        """
        sections = "".join(
            f"""
    echo "=== {title} ===" >> {detailed_file}
    if grep -q "{_kind_lines(kinds)}" "$records"
    then
        LC_ALL=C awk '{_whole_errors(kinds)}' "$records" >> {detailed_file} 2>/dev/null || echo "The errors could not be listed: awk failed on the report" >> {detailed_file}
    elif [ $? = 1 ]
    then
        echo "${{may_miss:-{none_found}}}" >> {detailed_file}
    else
        echo "The errors could not be listed: grep failed on the report" >> {detailed_file}
    fi
"""
            + (f'    echo "" >> {detailed_file}\n' if more else "")
            for title, kinds, none_found, more in (
                (
                    "All Detected Race Conditions",
                    _RACE_KINDS,
                    "No race conditions found",
                    True,
                ),
                (
                    "Lock Order Violations",
                    _LOCK_ORDER_KINDS,
                    "No lock order violations found",
                    True,
                ),
                (
                    "Thread API Issues",
                    _THREAD_API_KINDS,
                    "No thread API issues found",
                    False,
                ),
            )
        )
        # Each "elif [ $? = 1 ]" reads the status of the grep before it: 1 when it found
        # nothing, and more when it failed.
        # Each 'then' that can has its own line: with more than five semicolons
        # the command builder warns of the step's length.
        return f"""
echo "=== Detailed Helgrind Analysis for {service_name} ===" > {detailed_file}
echo "" >> {detailed_file}

{xml_report_reader(log_file, "helgrind")}
if [ "$copy_status" = 0 ]
then
    listed=$(grep -c "{_kind_lines(_LISTED_KINDS)}" "$records") {COUNTED}
    unlisted=$(grep -c "<error>" "$records") {COUNTED}
    unlisted=$((unlisted - listed))
fi
if [ -n "$unreadable" ]
then
    echo "Helgrind XML output file cannot be read (process(es)$unreadable) for detailed analysis" >> {detailed_file}
elif [ "$found" -gt 0 ] && [ -z "$records" ]
then
    echo "No temporary file could be created for the detailed analysis of the Helgrind XML output" >> {detailed_file}
elif [ "$copy_status" = "not read" ]
then
    echo "The temporary copy of the Helgrind XML output could not be read for detailed analysis" >> {detailed_file}
elif [ "$found" -gt 0 ] && [ "$copy_status" != 0 ]
then
    echo "The temporary copy of the Helgrind XML output could not be written in full for detailed analysis" >> {detailed_file}
elif [ "$found" -gt 0 ]
then
    if [ "$unlisted" -gt 0 ]
    then
        echo "Not listed here: $unlisted error(s) that are no race, lock order or thread API error; the summary counts them by kind" >> {detailed_file}
        echo "" >> {detailed_file}
    fi
    may_miss=""
    if [ "$complete" = no ]
    then
        may_miss="{SEE_THE_SUMMARY}"
    fi
{sections}else
    echo "Helgrind output file not found for detailed analysis" >> {detailed_file}
fi
step_status=$?
# Delete the copy, also a partial one
{DELETE_XML_COPY}
unset {XML_REPORT_VARIABLES} listed unlisted may_miss
{_END_WITH_STEP_STATUS}
"""

    def to_command(self, output_file: Optional[str] = None) -> str:
        """Generate the Helgrind wrapper prefix for the service's command.

        The builder appends ' "$@"'.

        Args:
            output_file: Optional output file path

        Returns:
            str: The valgrind invocation that runs the service under Helgrind
        """
        if output_file is None:
            output_file = self._get_config_value("output_file", "/tmp/helgrind.log")

        return self._build_helgrind_command(output_file)

    def update_environment(
        self,
        execution_environment: List["IExecutionEnvironment"],
        global_config: "GlobalConfig",
        plugin_manager: Optional["PluginManager"],
        services_managers: List[IServiceManager],
        test_config: "TestConfig",
    ) -> None:
        """Update environment for helgrind execution.

        Args:
            execution_environment: Current execution environment
            global_config: Global configuration
            plugin_manager: Plugin manager instance
            services_managers: List of service managers
            test_config: Test configuration
        """
        # Add any helgrind-specific environment updates here
        self.logger.debug("Updated environment for helgrind execution")
        pass
