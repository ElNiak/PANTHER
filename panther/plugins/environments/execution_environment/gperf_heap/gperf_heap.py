"""Google Performance Tools heap profiler execution environment plugin."""

import shlex
from typing import TYPE_CHECKING, List, Optional

"""
Memory heap profiling execution environment using Google Performance Tools (gperf) with shared utilities.

This plugin provides heap profiling capabilities for services by wrapping them
with gperf heap profiling tools and generating memory analysis reports.
Uses shared command generation utilities to eliminate code duplication.
"""

from panther.core.observer.management.event_manager import EventManager
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.environments.execution_environment.base_execution_environment import (
    BaseExecutionEnvironment,
)
from panther.plugins.environments.execution_environment.command_generation_utils import (
    create_execution_environment_builder,
    pprof_filter_arguments,
    profile_program_line,
)
from panther.plugins.environments.execution_environment.gperf_heap.config_schema import (
    GperfHeapConfig,
)
from panther.plugins.services.services_interface import IServiceManager

if TYPE_CHECKING:
    from panther.config.core.models.experiment import TestConfig
    from panther.config.core.models.global_config import GlobalConfig
    from panther.plugins.environments.execution_environment.execution_environment_interface import (
        IExecutionEnvironment,
    )
    from panther.plugins.plugin_manager import PluginManager

#: The shell line that picks the latest of the dumps the find line listed.
_LATEST_DUMP_LINE = 'latest_profile=$(echo "$profile_files" | sort -V | tail -1)'

#: The pprof the heap leak checker runs to name the frames of its report: the
#: absolute path the profile image's google-perftools package installs it at.
_LEAK_REPORT_PPROF = "/usr/bin/google-pprof"


@register_plugin(
    plugin_type=PluginType.EXECUTION_ENVIRONMENT,
    name="gperf_heap",
    version="1.0.0",
    description="Memory heap profiling execution environment using Google Performance Tools",
    author="PANTHER Team",
    capabilities=["heap_profiling", "memory_analysis", "leak_detection"],
    external_dependencies=["gperf"],
    runtime_mode="profile",  # Set to debug mode for comprehensive analysis
)
class GperfHeapEnvironment(BaseExecutionEnvironment):
    """Memory heap profiling execution environment using Google Performance Tools.

    This environment wraps services with gperf heap profiling to collect
    memory usage data and generate heap analysis reports. Uses shared command
    generation utilities for consistent and maintainable command building.
    """

    def __init__(
        self,
        env_config_to_test: GperfHeapConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ):
        """Initialize the gperf heap environment."""
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )

        self.target_platform = target_platform

    def is_service_compatible(self, service: IServiceManager) -> bool:
        """Say whether the service's implementation allows gperf profiling.

        Args:
            service: A service manager the environment selected.

        Returns:
            bool: False if the implementation sets gperf_compatible to false.
        """
        if getattr(
            service.service_config_to_test.implementation, "gperf_compatible", True
        ):
            return True
        self.logger.debug(
            "Skipping gperf heap profiling for %s (not gperf compatible)",
            getattr(service, "service_name", service.__class__.__name__),
        )
        return False

    def _setup_plugin_specific_environment(
        self, services_managers: List[IServiceManager], timestamp: str
    ):
        """Set up gperf heap profiling for the compatible selected services.

        The loop checks is_service_compatible again, for a caller that passes
        services without setup_environment. When the config turns the leak
        check on, each service the loop wraps gets one WARNING: a leak the
        checker finds makes the service exit with status 1.

        Args:
            services_managers: The service managers setup_environment passes:
                the ones the environment selected and is_service_compatible
                accepts
            timestamp: Timestamp for this execution (used for file naming)
        """
        for service in services_managers:
            if not self.is_service_compatible(service):
                continue

            # Create command builder using shared utilities
            command_builder = create_execution_environment_builder(
                service=service,
                environment_name="gperf_heap",
                timestamp=timestamp,
                register_output_callback=self.register_output_file,
                logger=self.logger,
            )

            # Register output files and get their paths
            heap_profile_file = command_builder.register_output_file(
                file_type="heap_profile",
                extension="prof",
                description="Heap profile data",
            )

            heap_analysis_file = command_builder.register_output_file(
                file_type="heap_analysis",
                extension="txt",
                description="Heap analysis results",
            )
            # Get service name for logging
            service_name = getattr(service, "service_name", service.__class__.__name__)

            heap_check_level = self._heap_check_level()
            if heap_check_level:
                self.logger.warning(
                    "gperf_heap runs %s under the heap leak checker "
                    "(HEAPCHECK=%s) beside the heap profiler: a leak it finds, "
                    "even one of a shell that launches the service, makes the "
                    "service exit with status 1, which ends the run early",
                    service_name,
                    heap_check_level,
                )

            # The service runs under 'env HEAPPROFILE=<prefix> LD_PRELOAD=<lib> ...'
            command_builder.add_wrapper_command(
                description=f"Setup gperf heap profiling for {service_name}",
                is_critical=False,
                main_command_wrapper=self.to_command(output_file=heap_profile_file),
            )

            # Add post-processing command for heap analysis generation
            post_process_cmd = self._build_post_processing_command(
                heap_profile_file, heap_analysis_file, service_name
            )

            # gperftools writes numbered dumps, <prefix>.0001.heap first, and never
            # the bare prefix: the analysis runs once the first dump exists.
            first_dump = f"{heap_profile_file}.0001.heap"
            command_builder.add_post_processing(
                input_file=first_dump,
                output_file=heap_analysis_file,
                processing_command=post_process_cmd,
                description="GPerf heap analysis",
            )

            # The full text report and the PDF wait for the same first dump; each
            # step finds the latest dump and its program itself.
            if self.env_config_to_test.generate_text_report:
                text_report_file = command_builder.register_output_file(
                    file_type="heap_text_report",
                    extension="txt",
                    description="Heap profile text report",
                )
                command_builder.add_post_processing(
                    input_file=first_dump,
                    output_file=text_report_file,
                    processing_command=self._build_pprof_step(
                        heap_profile_file, "--text --lines", text_report_file
                    ),
                    description="GPerf heap text report",
                    error_message="Failed to generate GPerf heap text report",
                )

            if self.env_config_to_test.generate_pdf:
                pdf_file = command_builder.register_output_file(
                    file_type="heap_profile_pdf",
                    extension="pdf",
                    description="Heap profile PDF visualization",
                )
                command_builder.add_post_processing(
                    input_file=first_dump,
                    output_file=pdf_file,
                    processing_command=self._build_pprof_step(
                        heap_profile_file, "--pdf", pdf_file
                    ),
                    description="GPerf heap PDF",
                    error_message="Failed to generate GPerf heap PDF",
                )

            # Build and apply all commands
            command_builder.build_and_apply(self.modify_service_commands)

    def _build_heap_environment_vars(self, heap_profile_file: str) -> dict:
        """Build the environment variables for gperf heap profiling.

        LD_PRELOAD preloads tcmalloc_library, or the default
        libtcmalloc_and_profiler.so.4 when it is None. HEAPCHECK is the level
        _heap_check_level returns; when it is set, PPROF_PATH names
        /usr/bin/google-pprof, so the leak report names each frame.

        Args:
            heap_profile_file: Path to write heap profile data

        Returns:
            dict: Environment variables for heap profiling
        """
        tcmalloc_library = (
            self._get_config_value("tcmalloc_library")
            or "/usr/lib/x86_64-linux-gnu/libtcmalloc_and_profiler.so.4"
        )
        env_vars = {
            "HEAPPROFILE": heap_profile_file,
            "LD_PRELOAD": tcmalloc_library + ":$LD_PRELOAD",
        }

        # Add sampling frequency if configured
        allocation_interval = self._get_config_value("heap_profile_allocation_interval")
        if allocation_interval:
            env_vars["HEAP_PROFILE_ALLOCATION_INTERVAL"] = str(allocation_interval)

        inuse_interval = self._get_config_value("heap_profile_inuse_interval")
        if inuse_interval:
            env_vars["HEAP_PROFILE_INUSE_INTERVAL"] = str(inuse_interval)

        time_interval = self._get_config_value("heap_profile_time_interval")
        if time_interval:
            env_vars["HEAP_PROFILE_TIME_INTERVAL"] = str(time_interval)

        # Add heap check level if configured, and the pprof its report runs
        heap_check_level = self._heap_check_level()
        if heap_check_level:
            env_vars["HEAPCHECK"] = heap_check_level
            env_vars["PPROF_PATH"] = _LEAK_REPORT_PPROF

        # Add profile options
        if self._get_config_value("profile_mmap"):
            env_vars["HEAP_PROFILE_MMAP"] = "true"

        if self._get_config_value("only_mmap_profile"):
            env_vars["HEAP_PROFILE_ONLY_MMAP"] = "true"

        return env_vars

    def _heap_check_level(self) -> Optional[str]:
        """Return the HEAPCHECK level the config asks for.

        heap_check_type wins when it is set; otherwise enable_leak_check gives
        'normal', or 'local' when leak_check_at_exit is off.

        Returns:
            Optional[str]: The level, or None when the config asks for no leak
            check.
        """
        heap_check_type = self._get_config_value("heap_check_type")
        if heap_check_type:
            return str(heap_check_type)
        if self._get_config_value("enable_leak_check"):
            # 'local' checks only explicit checker scopes, with no check at exit
            at_exit = self._get_config_value("leak_check_at_exit")
            return "normal" if at_exit else "local"
        return None

    def _build_post_processing_command(
        self, heap_profile_file: str, heap_analysis_file: str, service_name: str
    ) -> str:
        """Build the post-processing command for generating heap analysis.

        pprof gets the program that the dump's own memory map names, after
        pprof_options and the function filters.

        Args:
            heap_profile_file: Path to heap profile file
            heap_analysis_file: Path to heap analysis file
            service_name: Name of the service being profiled

        Returns:
            str: Complete post-processing command
        """
        pprof_binary = self.env_config_to_test.pprof_binary
        pprof_arguments = self._pprof_arguments()
        find_dumps_line = self._find_dumps_line(heap_profile_file)
        program_line = profile_program_line('"$latest_profile"')

        return f"""
# Generate GPerf heap analysis
echo "=== GPerf Heap Analysis ===" > {heap_analysis_file}
echo "Generated at: $(date)" >> {heap_analysis_file}
echo "" >> {heap_analysis_file}

# Find the main process's numbered dumps (<prefix>.NNNN.heap); a forked
# child's <prefix>_<pid>.NNNN.heap dumps are left out. This step runs only once
# <prefix>.0001.heap exists, so the list is never empty.
{find_dumps_line}

# Get the latest profile file
{_LATEST_DUMP_LINE}
echo "Analyzing profile: $latest_profile" >> {heap_analysis_file}
echo "" >> {heap_analysis_file}

# The program that wrote the dump, empty when its memory map names none
{program_line}

# Generate top memory consumers (pprof runs first, so its own status decides;
# in the else branch $? is that status)
echo "=== Top Memory Consumers ===" >> {heap_analysis_file}
if report=$({pprof_binary} --text --lines{pprof_arguments} ${{program:+"$program"}} "$latest_profile" 2>/dev/null); then
    echo "$report" | head -20 >> {heap_analysis_file}
else
    echo "Failed to generate text report (pprof exit status $?)" >> {heap_analysis_file}
fi

echo "Heap analysis completed for {service_name}" >> /app/logs/{service_name}_heap_analysis.log
""".strip()

    def _build_pprof_step(
        self, heap_profile_file: str, report_options: str, output_file: str
    ) -> str:
        """Build a post-run step that writes one pprof report of the latest dump.

        The step finds the latest dump and the program its memory map names
        itself. pprof runs last, so the step's error message follows its exit
        status.

        Args:
            heap_profile_file: The heap profile prefix the service's dumps start with
            report_options: pprof's report options, such as '--pdf'
            output_file: Path the report is written to

        Returns:
            str: The step's shell lines
        """
        pprof_binary = self.env_config_to_test.pprof_binary
        return "\n".join(
            [
                self._find_dumps_line(heap_profile_file),
                _LATEST_DUMP_LINE,
                profile_program_line('"$latest_profile"'),
                f"{pprof_binary} {report_options}{self._pprof_arguments()} "
                f'${{program:+"$program"}} "$latest_profile" > {output_file}',
            ]
        )

    @staticmethod
    def _find_dumps_line(heap_profile_file: str) -> str:
        """Return the shell line that lists the main process's numbered dumps."""
        return (
            f"profile_files=$(find $(dirname {heap_profile_file}) -name "
            f'"$(basename {heap_profile_file}).[0-9]*.heap" -type f 2>/dev/null)'
        )

    def _pprof_arguments(self) -> str:
        """Return pprof_options and the function filters as pprof's extra words.

        Each word is quoted for the shell and preceded by a space; the text is
        empty when every list is empty, so a call without them is unchanged.

        Returns:
            str: The words, each after a space
        """
        config = self.env_config_to_test
        words = [shlex.quote(option) for option in config.pprof_options]
        words.extend(
            pprof_filter_arguments(
                config.exclude_functions, config.include_only_functions
            )
        )
        return "".join(f" {word}" for word in words)

    def to_command(self, output_file: Optional[str] = None) -> str:
        """Generate the gperf heap profiling wrapper prefix for the service's command.

        The builder appends ' "$@"'.

        Args:
            output_file: Optional heap profile prefix

        Returns:
            str: The 'env' invocation that sets HEAPPROFILE, preloads tcmalloc and
            sets the other heap profiling variables, with HEAPCHECK and
            PPROF_PATH when the config turns the leak check on
        """
        if output_file is None:
            output_file = "/tmp/heap_profile"

        env_vars = self._build_heap_environment_vars(output_file)
        env_string = " ".join([f"{k}={v}" for k, v in env_vars.items()])

        return f"env {env_string}"

    def update_environment(
        self,
        execution_environment: List["IExecutionEnvironment"],
        global_config: "GlobalConfig",
        plugin_manager: Optional["PluginManager"],
        services_managers: List[IServiceManager],
        test_config: "TestConfig",
    ) -> None:
        """Update environment for gperf heap profiling execution.

        Args:
            execution_environment: Current execution environment
            global_config: Global configuration
            plugin_manager: Plugin manager instance
            services_managers: List of service managers
            test_config: Test configuration
        """
        # Add any gperf heap-specific environment updates here
        self.logger.debug("Updated environment for gperf heap profiling execution")
        pass
