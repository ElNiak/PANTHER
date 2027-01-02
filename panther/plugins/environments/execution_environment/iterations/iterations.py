"""Iterations execution environment: runs a service's command several times.

This plugin creates a wrapper script that executes the original command multiple times,
useful for statistical analysis, stress testing, and measuring performance variance.
The iterations run one after the other, or, with ``parallel`` set, all at once.
They share the service's container. The ``iterations`` line of a test is another
setting: it replays the whole test, each time with new services.
"""

from typing import TYPE_CHECKING, Any, List, Optional, Tuple

from panther.core.observer.management.event_manager import EventManager
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.environments.execution_environment.base_execution_environment import (
    BaseExecutionEnvironment,
)
from panther.plugins.environments.execution_environment.command_generation_utils import (
    create_execution_environment_builder,
)
from panther.plugins.environments.execution_environment.iterations.config_schema import (
    IterationsConfig,
)
from panther.plugins.services.services_interface import IServiceManager

if TYPE_CHECKING:
    from panther.config.core.models.experiment import TestConfig
    from panther.config.core.models.global_config import GlobalConfig
    from panther.plugins.environments.execution_environment.execution_environment_interface import (
        IExecutionEnvironment,
    )
    from panther.plugins.plugin_manager import PluginManager

# The awk program that summarises the iteration log. A completed line reads:
# "Completed iteration 2 of 3 (exit code: 0, duration: 4s)", so field 8 is the
# exit code and field 10 the duration. The header reads: "Starting iterations
# wrapper for 3 iterations", so field 5 is the configured count. The script
# writes "Executing command: ..." once per iteration, right before it runs the
# service. Each header starts an attempt and resets the counts; the minimum and
# maximum start over through the "runs == 1" guards. Each reset stands on its
# own line: the command builder warns about a command holding more than five
# semicolons, and the setup step that writes this program holds three more. A
# header counts only at the start of a line: one written after a line that a
# killed attempt left without its newline starts no attempt, so its iterations
# are added to the killed attempt's and the attempts line leaves it out.
_SUMMARY_AWK_PROGRAM = """/^Starting iterations wrapper for / {
    configured = $5
    attempts++
    runs = 0
    failures = 0
    started = 0
    total = 0
}
/^Executing command:/ {
    started++
}
/^Completed iteration / {
    runs++
    code = $8
    sub(/,$/, "", code)
    if (code != 0) failures++
    d = $10
    sub(/s\\)$/, "", d)
    d += 0
    total += d
    if (runs == 1 || d < low) low = d
    if (runs == 1 || d > high) high = d
}
END {
    printf "runs: %d\\nfailures: %d\\n", runs, failures
    if (runs > 0) {
        printf "min_duration: %ds\\n", low
        printf "mean_duration: %.2fs\\n", total / runs
        printf "max_duration: %ds\\n", high
    }
    printf "configured: %d\\nstarted: %d\\n", configured, started
    if (started > runs) print "cut_short: 1"
    if (attempts > 1) printf "attempts: %d\\n", attempts
}"""

# The largest seed a tester reads: a C int. The number after it is 1.
_LARGEST_SEED = 2**31 - 1

# The step of both scripts that gives each start a seed of its own, for a
# service whose manager sets seed_counts_up_per_start. It copies the command
# into started_command, and from the second iteration on, every word that is
# "seed=" and digits holds the command's number plus the iteration's number
# minus 1. All other words are copied as they are. 10# keeps a leading 0 from
# making the number octal, and the remainders keep even a number too long for
# the shell from 1 to the largest seed. It holds no semicolon: see above.
_COUNT_SEED_UP = f"""    # The seed of the command, then the next one at each later iteration
    started_command=()
    for started_word in "$@"
    do
        if [ $iteration -gt 1 ] && [[ "$started_word" =~ ^seed=[0-9]+$ ]]
        then
            started_word="seed=$(( (10#${{started_word#seed=}} % {_LARGEST_SEED} + {_LARGEST_SEED} + iteration - 2) % {_LARGEST_SEED} + 1 ))"
        fi
        started_command+=("$started_word")
    done

"""


@register_plugin(
    plugin_type=PluginType.EXECUTION_ENVIRONMENT,
    name="iterations",
    version="1.0.0",
    description="Repeats a service's command inside its container",
    author="PANTHER Team",
    capabilities=["iterative_testing", "statistical_analysis", "performance_variance"],
    external_dependencies=[],
    runtime_mode="minimal",  # Set to minimal mode for reduced resource usage
)
class IterationsEnvironment(BaseExecutionEnvironment):
    """Execution environment that repeats a service's command in its container.

    This environment creates a wrapper script that executes the original command
    multiple times with optional delays between iterations, collecting execution
    statistics and results. With ``parallel`` set, the script starts every
    iteration at once, without delays, and waits for all of them.

    Every iteration runs the same command, with one exception. A service whose
    manager has the attribute ``seed_counts_up_per_start`` set to True, as the
    Ivy tester's has for a QUIC test, gets a seed of its own at each start:
    each word of its command that is ``seed=`` and digits keeps its number at
    the first iteration and holds that number plus k - 1 at iteration k, with 1
    after 2147483647. The log's "Executing command:" lines show the words that
    ran. A manager without the attribute keeps its words.
    """

    # Without a services list, iterations repeats every service, so each run
    # of the IUT is paired with a run of the tester.
    wraps_testers_by_default = True

    def __init__(
        self,
        env_config_to_test: IterationsConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ):
        """Initialize the iterations environment."""
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )

        self.target_platform = target_platform

    def _setup_plugin_specific_environment(
        self, services_managers: List[IServiceManager], timestamp: str
    ):
        """Set up iterative testing environment using shared utilities.

        Args:
            services_managers: List of service managers to run iterations on
            timestamp: Timestamp for this execution (used for file naming)
        """
        # Get iterations and delay config values
        iterations = self._get_config_value("iterations", 1)
        delay = self._get_config_value("delay_between_iterations", 0)
        aggregate_results = self._get_config_value("aggregate_results", True)
        parallel = self._get_config_value("parallel", False)

        if parallel:
            self.logger.info(
                "Setting up iterations environment for %d iterations, all at "
                "once (the %ds delay between iterations is ignored)",
                iterations,
                delay,
            )
        else:
            self.logger.info(
                "Setting up iterations environment for %d iterations with %ds delay",
                iterations,
                delay,
            )

        # Only set up iterations wrapper if we have more than 1 iteration
        if iterations <= 1:
            self.logger.info("Single iteration configured, no wrapper needed")
            return

        for service in services_managers:
            service_name = getattr(service, "service_name", service.__class__.__name__)

            # The role is a ProtocolRole (a str enum) or a lowercase string.
            role = getattr(service, "role", None)
            if parallel and getattr(role, "value", role) == "server":
                self.logger.warning(
                    "Service %s has the server role: its parallel iterations "
                    "share its port, so they collide when they bind it",
                    service_name,
                )

            # Create command builder using shared utilities
            command_builder = create_execution_environment_builder(
                service=service,
                environment_name="iterations",
                timestamp=timestamp,
                register_output_callback=self.register_output_file,
                logger=self.logger,
            )

            iteration_log = command_builder.register_output_file(
                file_type="iterations",
                extension="log",
                description=f"Iteration execution log for {iterations} iterations",
            )
            summary_file = None
            if aggregate_results:
                summary_file = command_builder.register_output_file(
                    file_type="iterations_summary",
                    extension="txt",
                    description=f"Summary of the {iterations} iterations",
                )
            script_path = self.to_command(service_name=service_name)

            # With a summary, the setup step writes the awk program once, and
            # the script rewrites the summary with it at its header, as each
            # iteration starts and as each completes: Docker Compose's teardown
            # kills a container before its post-run step runs, and the summary
            # then holds the script's last rewrite. Each rewrite goes through a
            # temporary file moved into place, so a kill during one leaves the
            # previous summary whole. Each rewrite first checks that the
            # program can be read: when the setup step left no program file,
            # the summary keeps its last rewrite and no empty file is written.
            # The setup step writes the program through a temporary file too,
            # moved into place only once the write succeeded, so a failed
            # write leaves no new program file and no temporary file, never a
            # cut one; on a restarted container whose /tmp was kept, the
            # program of the earlier start stays. A failed write adds a line
            # naming the program to the service's setup log and keeps the
            # step's status: without the program the iterations still run
            # when the wrapper script is written, and the post-run step logs
            # that it did not rewrite the summary. A failed write of the
            # wrapper script stops the container at setup, before the service
            # starts (see the setup step below). With parallel iterations only
            # the script itself rewrites it, at its header, once every
            # iteration has started and as it collects each iteration in turn,
            # so no two rewrites share the temporary file.
            summary_program = f"/tmp/iterations_summary_{service_name}.awk"
            summary_program_setup = ""
            rewrite_summary = ""
            if summary_file:
                summary_program_setup = (
                    "# Write the awk program that summarises the iteration log,\n"
                    "# through a temporary file moved into place once written\n"
                    f"cat > \"{summary_program}.tmp\" << 'AWK_EOF'"
                    f' && mv -f "{summary_program}.tmp" "{summary_program}"'
                    " || echo "
                    f'"Iterations summary program not written: {summary_program}"'
                    f" >> /app/logs/{service_name}_exec_env_setup.log\n"
                    f"{_SUMMARY_AWK_PROGRAM}\n"
                    "AWK_EOF\n"
                    f'rm -f "{summary_program}.tmp"\n\n'
                )
                rewrite_summary = (
                    f'[ -r "{summary_program}" ] && '
                    + self._build_summary_command(
                        summary_program, "$iterations_log", f"{summary_file}.tmp"
                    )
                    + f' && mv -f "{summary_file}.tmp" "{summary_file}"'
                )
            # The header's rewrite stands on its own line, right after the
            # header's echo, and each loop rewrite on the line after its echo;
            # without a summary, neither adds a line to the script.
            rewrite_at_header = f"{rewrite_summary}\n" if rewrite_summary else ""
            rewrite_in_loop = f"\n    {rewrite_summary}" if rewrite_summary else ""

            # Only a real True counts: any other manager keeps its command.
            counts_seed_up = getattr(service, "seed_counts_up_per_start", False) is True
            if counts_seed_up:
                self.logger.info(
                    "Service '%s': each seed=<number> word of its command counts "
                    "up by one per iteration; the iteration log shows the command "
                    "of each",
                    service_name,
                )

            if parallel:
                wrapper_script_content = self._build_parallel_script(
                    iteration_log,
                    iterations,
                    rewrite_at_header,
                    rewrite_in_loop,
                    counts_seed_up,
                )
            else:
                count_seed_up, logged_words, words = self._words_of_each_start(
                    counts_seed_up
                )
                # Create the iterations wrapper script
                wrapper_script_content = f"""#!/bin/bash
iterations_log="{iteration_log}"
iterations_count={iterations}
delay_between={delay}

echo "Starting iterations wrapper for $iterations_count iterations" >> "$iterations_log"
{rewrite_at_header}
# The script exits with the status of the most recent failing iteration (0 when
# every iteration passed), so the run reports a failure, a crash or a timeout.
last_failure=0

for iteration in $(seq 1 $iterations_count); do
    echo "Starting iteration $iteration of $iterations_count" >> "$iterations_log"
    if [ $iteration -gt 1 ] && [ $delay_between -gt 0 ]; then
        echo "Waiting $delay_between seconds between iterations..." >> "$iterations_log"
        sleep $delay_between
    fi

{count_seed_up}    # Execute the wrapped command
    echo "Executing command: {logged_words}" >> "$iterations_log"{rewrite_in_loop}
    start_time=$(date +%s)
    "{words}"
    exit_code=$?
    end_time=$(date +%s)
    duration=$((end_time - start_time))

    echo "Completed iteration $iteration of $iterations_count (exit code: $exit_code, duration: ${{duration}}s)" >> "$iterations_log"{rewrite_in_loop}

    # A failed iteration does not stop the others
    if [ $exit_code -ne 0 ]; then
        last_failure=$exit_code
        echo "Iteration $iteration failed with exit code $exit_code, continuing..." >> "$iterations_log"
    fi
done

echo "All iterations completed" >> "$iterations_log"
exit $last_failure
"""

            # Setup step: write the script the wrapper runs through a temporary
            # file, made executable and moved into place only once written. A
            # failed write removes the temporary file, writes no "Added" line
            # and ends the step non-zero: the entrypoint runs the step as
            # critical, so the container stops before the service starts. The
            # failed write leaves no new script; on a restarted container whose
            # /tmp was kept, the script of the earlier start stays.
            script_setup_cmd = f"""
{summary_program_setup}# Create iterations wrapper script, through a temporary file
# made executable and moved into place once written
cat > {script_path}.tmp << 'ITER_EOF' && chmod +x {script_path}.tmp && mv -f {script_path}.tmp {script_path}
{wrapper_script_content}
ITER_EOF
wrapper_status=$?
rm -f {script_path}.tmp
[ "$wrapper_status" -eq 0 ] && echo "Added iterations wrapper for {iterations} iterations" >> /app/logs/{service_name}_exec_env_setup.log
""".strip()

            # The wrapper is the script's path; the builder appends "$@", which
            # the entrypoint replaces with the service's command.
            command_builder.add_wrapper_command(
                description=f"Setup iterations wrapper for {service_name} ({iterations} iterations)",
                is_critical=False,
                setup_commands=[script_setup_cmd],
                main_command_wrapper=script_path,
            )

            if summary_file:
                # The final rewrite goes through the temporary file too, so a
                # kill during it leaves the script's last summary whole. Without
                # the program it leaves the summary as it is and says so in the
                # setup log. Either way it then removes the temporary file, which
                # a kill during one of the script's rewrites or a failed final
                # rewrite left, and keeps the status of the if, so the failure
                # line the post-processing template adds still follows a failed
                # rewrite.
                summary_step = (
                    f'if [ -r "{summary_program}" ]; then\n'
                    "        "
                    + self._build_summary_command(
                        summary_program, iteration_log, f"{summary_file}.tmp"
                    )
                    + f' && mv -f "{summary_file}.tmp" "{summary_file}"\n'
                    "    else\n"
                    "        echo "
                    f'"Iterations summary not rewritten: cannot read {summary_program}"'
                    f" >> /app/logs/{service_name}_exec_env_setup.log\n"
                    "    fi\n"
                    "    summary_status=$?\n"
                    f'    rm -f "{summary_file}.tmp"\n'
                    '    [ "$summary_status" -eq 0 ]'
                )
                command_builder.add_post_processing(
                    input_file=iteration_log,
                    output_file=summary_file,
                    processing_command=summary_step,
                    description="iterations summary",
                    error_message="Failed to write the iterations summary",
                )

            # Apply the configuration
            command_builder.build_and_apply(self.modify_service_commands)

            self.logger.info(
                "Enhanced service %s with iterations wrapper for %d iterations",
                service_name,
                iterations,
            )

        self.logger.info("Iterations environment setup completed")

    @staticmethod
    def _words_of_each_start(counts_seed_up: bool) -> Tuple[str, str, str]:
        """Return how a script makes, logs and runs the command of one start.

        Args:
            counts_seed_up: Whether each start gets a seed of its own

        Returns:
            tuple: The step that makes the command's words, or "" when they
                stay as they are; the words for the log line; the words to run
        """
        if counts_seed_up:
            return _COUNT_SEED_UP, "${started_command[*]}", "${started_command[@]}"
        return "", "$*", "$@"

    @classmethod
    def _build_parallel_script(
        cls,
        iteration_log: str,
        iterations: int,
        rewrite_on_its_line: str,
        rewrite_in_loop: str,
        counts_seed_up: bool = False,
    ) -> str:
        """Build the wrapper script that runs every iteration at once.

        Each iteration runs in a background subshell, which writes the same
        "Completed iteration" line as the sequential script and exits with the
        service's status. The subshell runs the service in the background
        and waits for it, so its TERM trap can stop the service at once. The
        script then waits for each iteration in iteration order and exits with
        the status of the highest-numbered failing iteration. The script, never
        a subshell, rewrites the summary: at its header, once every iteration
        has started, and after it has waited for each iteration.

        A TERM to the script, once its trap is set, sends a TERM to every
        iteration still running and exits 143; each iteration sends a TERM to
        its service the same way and exits 143 without a "Completed" line. Both
        traps read the shell's job table, which holds a background job from the
        moment it is started, so a TERM during the launches also reaches the
        iteration started last. The table may still list the most recent job
        after it ends, until ``wait`` collects it, so a TERM can still be sent
        to the pid of an iteration or a service that has ended, which the
        system may have given to another process. The script passes a TERM on
        once, so a service that is still starting can miss it and run on, and at
        the run timeout each service also gets the TERM that ``timeout`` sends
        to its whole process group. Each service starts with empty standard
        input, as the entrypoint starts the script itself, and with INT ignored,
        as bash starts a background job of a script. A TERM before every
        iteration has started leaves the summary of the header's rewrite, which
        the post-run step rewrites from the log. An INT does the
        same as a TERM and also ends the script with 143, unless the script
        started with INT ignored, as a background job of a non-interactive
        shell does: an INT then does nothing.

        Args:
            iteration_log: Path of the log the script writes
            iterations: The number of iterations
            rewrite_on_its_line: The summary rewrite and a newline, or ""
                without a summary
            rewrite_in_loop: A newline, the loop's indent and the summary
                rewrite, or "" without a summary
            counts_seed_up: Whether each iteration gets a seed of its own

        Returns:
            str: The wrapper script's text
        """
        count_seed_up, logged_words, words = cls._words_of_each_start(counts_seed_up)
        return f"""#!/bin/bash
iterations_log="{iteration_log}"
iterations_count={iterations}

echo "Starting iterations wrapper for $iterations_count iterations" >> "$iterations_log"
{rewrite_on_its_line}
# Every iteration starts at once, each in a background subshell that runs the
# service in the background and waits for it, so a TERM stops the service too.
# The script exits with the status of the highest-numbered failing iteration (0
# when every iteration passed), so the run reports a failure, a crash or a
# timeout. A TERM to the script sends a TERM to every iteration still running,
# which sends one to its service, and the script exits 143. An INT does the
# same, unless the script started with INT ignored, as a background job of a
# non-interactive shell does. The traps read the job table, which holds each
# background job from its start, so a TERM during the launches reaches the
# iteration started last too. A service still starting when its TERM arrives
# can miss it. Only the script rewrites the summary, never two iterations at
# once.
pids=""
trap "kill \\$(jobs -p) 2>/dev/null; exit 143" TERM INT

for iteration in $(seq 1 $iterations_count); do
    echo "Starting iteration $iteration of $iterations_count" >> "$iterations_log"
{count_seed_up}    echo "Executing command: {logged_words}" >> "$iterations_log"
    (
        trap "kill \\$(jobs -p) 2>/dev/null; exit 143" TERM INT
        start_time=$(date +%s)
        "{words}" &
        child=$!
        wait $child
        exit_code=$?
        end_time=$(date +%s)
        duration=$((end_time - start_time))
        echo "Completed iteration $iteration of $iterations_count (exit code: $exit_code, duration: ${{duration}}s)" >> "$iterations_log"
        exit $exit_code
    ) &
    pids="$pids $!"
done
{rewrite_on_its_line}
last_failure=0
iteration=0
for pid in $pids; do
    iteration=$((iteration + 1))
    wait $pid
    exit_code=$?{rewrite_in_loop}

    # A failed iteration does not stop the others
    if [ $exit_code -ne 0 ]; then
        last_failure=$exit_code
        echo "Iteration $iteration failed with exit code $exit_code, continuing..." >> "$iterations_log"
    fi
done

echo "All iterations completed" >> "$iterations_log"
exit $last_failure
"""

    @staticmethod
    def _build_summary_command(
        summary_program: str, iteration_log: str, summary_file: str
    ) -> str:
        """Build the command that summarises the iteration log.

        It reads the wrapper script's "Completed iteration" lines and writes the
        number of runs, the number that exited non-zero, and the minimum, mean
        and maximum duration in seconds. Only the iterations that completed are
        counted there: one the run timeout cut short has no "Completed" line.
        It then writes the configured number of iterations, from the script's
        "Starting iterations wrapper" header, and the number started, from the
        "Executing command:" lines the script writes just before it runs the
        service, after any delay between iterations. "cut_short: 1" follows
        when a started iteration did not complete. An iteration the run cut
        short during that delay never ran the service: it is neither started
        nor cut short. A run cut between the "Executing command:" line and the
        service's start, or between the service's exit and the "Completed"
        line, still reads as cut short.

        The script runs this command at its header, as each iteration starts
        and as each completes, writing a temporary file it then moves onto the
        summary, and the post-run step runs it once more on the whole log, the
        same way, then removes a temporary file a kill during a rewrite or a
        failed final rewrite left. A run killed with its container, which skips
        the post-run step or cuts it before its move, thus leaves the summary
        of the script's last rewrite: while an iteration runs, that summary
        reads it as cut short. With parallel iterations the script runs it at
        its header, once every iteration has started and after it has waited
        for each iteration, in iteration order: an iteration that completes
        before an earlier one is counted at that earlier one's rewrite. Each
        of these runs is skipped when the program cannot be read, so a missing
        program file leaves the summary as it was, and the post-run step logs
        that it did not rewrite it. The setup step writes the program through
        a temporary file it moves into place only once the write succeeded,
        so a failed write leaves no new program file and no temporary file,
        never an empty or cut one, and adds a line naming the program to the
        service's setup log. On a restarted container whose /tmp was kept,
        the program of the earlier start stays, and these runs use it. A
        program file that is empty or cut short all the same still runs.

        One log serves the whole experiment, and a restarted container runs
        the script again into it. Each "Starting iterations wrapper" header
        restarts the counts, so the summary counts the last attempt in the log
        when it is written, and "attempts: N" follows only when the log holds
        more than one attempt. An earlier attempt, even a complete one, is not
        in the counts: only the attempts line shows it. A header counts only at
        the start of a line. When a killed attempt left its last line without a
        newline, the next header ends that line and is not seen: the iterations
        after it are added to the killed attempt's, under that attempt's
        configured count (0 when the torn line was the first header, cut before
        the count), and the attempts line leaves it out.

        The script copies the service's command into its "Executing command:"
        line, so an argument holding a newline followed by the start of one of
        the counted lines writes a line the summary cannot tell from a real
        one. "Starting iterations wrapper for" text restarts the counts in the
        middle of the attempt, sets the configured count to the one in that
        line, and counts as one more attempt. "Executing command:" text counts
        as one more start, and "Completed iteration" text as one more run, with
        the exit code and the duration that line holds.

        Args:
            summary_program: Path of the awk program the setup step writes
            iteration_log: Path of the log the wrapper script writes
            summary_file: Path of the summary file to write

        Returns:
            str: The awk command that writes the summary
        """
        return f'awk -f "{summary_program}" "{iteration_log}" > "{summary_file}"'

    def update_environment(
        self,
        execution_environment: List["IExecutionEnvironment"],
        global_config: "GlobalConfig",
        plugin_manager: Optional["PluginManager"],
        services_managers: List[IServiceManager],
        test_config: "TestConfig",
    ) -> None:
        """Update environment for iterations execution.

        This method is called to update the environment configuration
        for iterations-specific requirements.

        Args:
            execution_environment: Current execution environment
            global_config: Global configuration
            plugin_manager: Plugin manager instance
            services_managers: List of service managers
            test_config: Test configuration
        """
        self.logger.debug("Updated environment for iterations execution")

    def to_command(self, *args: Any, **kwargs: Any) -> str:
        """Generate the iterations wrapper: the path of the iterations script.

        The setup step writes the script at this path, and the path is the
        service's wrapper: the builder appends "$@", which the entrypoint
        replaces with the service's command, and the script runs that command
        once per iteration.

        Args:
            *args: Variable arguments (for compatibility with base class)
            **kwargs: Keyword arguments (for compatibility with base class)
                - service_name: Name of the service, which names the script

        Returns:
            Path to the iterations wrapper script, without "$@"; "" when
            iterations is 1
        """
        # Extract service_name from args/kwargs for compatibility
        service_name = kwargs.get("service_name")
        if not service_name and args:
            service_name = args[0] if isinstance(args[0], str) else None

        iterations = self._get_config_value("iterations", 1)

        if iterations <= 1:
            # No wrapper needed for single iteration
            return ""

        # Return the path to the wrapper script that will be created
        service_part = f"_{service_name}" if service_name else ""
        return f"/tmp/iterations_wrapper{service_part}.sh"
