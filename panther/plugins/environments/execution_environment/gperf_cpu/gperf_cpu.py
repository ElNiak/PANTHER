"""Google Performance Tools CPU profiler execution environment plugin."""

import logging
from typing import TYPE_CHECKING, List, Optional

"""
Refactored gperf CPU execution environment using shared command generation utilities.

This demonstrates how the shared utilities eliminate duplication and simplify
plugin implementation while maintaining all functionality.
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
    pprof_filter_arguments,
    profile_program_line,
)
from panther.plugins.environments.execution_environment.gperf_cpu.config_schema import (
    GperfCpuConfig,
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
    name="gperf_cpu",
    version="1.0.0",
    description="Google Performance Tools CPU profiling environment",
    author="PANTHER Team",
    capabilities=["cpu_profiling", "performance_analysis"],
    external_dependencies=["libgoogle-perftools-dev", "google-perftools"],
    runtime_mode="profile",
)
class GperfCpuEnvironment(BaseExecutionEnvironment):
    """CPU profiling execution environment using gperftools.

    This environment uses shared command generation utilities to eliminate
    code duplication while providing comprehensive CPU profiling capabilities.
    """

    def __init__(
        self,
        env_config_to_test: GperfCpuConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ):
        """Initialize the gperf CPU environment."""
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
            "Skipping gperf CPU profiling for %s (not gperf compatible)",
            getattr(service, "service_name", service.__class__.__name__),
        )
        return False

    def _setup_plugin_specific_environment(
        self, services_managers: List[IServiceManager], timestamp: str
    ):
        """Set up gperf CPU profiling for compatible services using shared utilities.

        The loop checks is_service_compatible again, for a caller that passes
        services without setup_environment.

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
                environment_name="gperf_cpu",
                timestamp=timestamp,
                register_output_callback=self.register_output_file,
                logger=self.logger,
            )

            # Register output files and get their paths
            profile_file = command_builder.register_output_file(
                file_type="cpu_profile",
                extension="prof",
                description="CPU profile data",
            )

            # The service runs under 'env LD_PRELOAD=<profiler> CPUPROFILE=<file> ...'.
            # The entrypoint checks only that 'env' exists: in an image without the
            # profiler library the loader reports the LD_PRELOAD it cannot load,
            # ignores it, and the service runs unprofiled.
            command_builder.add_wrapper_command(
                description=f"Setup gperf CPU profiling for {command_builder.service_name}",
                is_critical=False,
                main_command_wrapper=self.to_command(output_file=profile_file),
            )

            # Add post-processing for PDF generation if enabled
            generate_pdf = self._get_config_value("generate_pdf")
            if generate_pdf:
                pdf_file = command_builder.register_output_file(
                    file_type="cpu_profile_pdf",
                    extension="pdf",
                    description="CPU profile PDF visualization",
                )

                # Build pprof command with optional parameters
                pprof_command = [self.env_config_to_test.pprof_binary, "--pdf"]
                if self.env_config_to_test.pprof_options:
                    pprof_command.extend(self.env_config_to_test.pprof_options)

                # Add filtering options
                pprof_command.extend(
                    pprof_filter_arguments(
                        self.env_config_to_test.exclude_functions,
                        self.env_config_to_test.include_only_functions,
                    )
                )

                # The program comes from the profile's own memory map; an empty
                # profile names none, and pprof then gets no word for it. pprof
                # comes last: the step's error message follows its exit status.
                pprof_command.extend(['${program:+"$program"}', profile_file])
                processing_command = (
                    f"{profile_program_line(profile_file)}\n"
                    f"    {' '.join(pprof_command)} > {pdf_file}"
                )

                command_builder.add_post_processing(
                    input_file=profile_file,
                    output_file=pdf_file,
                    processing_command=processing_command,
                    description="CPU profile PDF generation",
                    file_type="cpu_profile_pdf",
                    error_message="Failed to generate CPU profile PDF",
                )

            # A child process that inherits the profiler writes '<profile>_<pid>'
            # (gperftools' naming). The step runs only when the main profile exists,
            # and keeps it; when the command is a launcher, the program's own profile
            # is such a child profile and goes too. The glob removes any
            # <profile>_* file; PANTHER writes no other file by that name. Its
            # setup-log line reads "Generated child CPU profile removal: <main
            # profile>", add_post_processing's fixed text.
            if not self.env_config_to_test.profile_children:
                command_builder.add_post_processing(
                    input_file=profile_file,
                    output_file=profile_file,
                    processing_command=f"rm -f {profile_file}_*",
                    description="child CPU profile removal",
                    error_message="Failed to remove the child CPU profiles",
                )

            # Build and apply all commands to the service
            results = command_builder.build_and_apply(self.modify_service_commands)

            self.logger.info(
                "Successfully configured gperf CPU profiling for service %s",
                command_builder.service_name,
            )
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "Applied modifications: %s", masked_command_text(results)
                )

    def to_command(self, output_file: Optional[str] = None) -> str:
        """Generate the gperf CPU profiling wrapper prefix for the service's command.

        The builder appends ' "$@"'.

        Args:
            output_file: Optional output file path

        Returns:
            str: The 'env' invocation that preloads the profiler library and sets
            the CPUPROFILE variables
        """
        if output_file is None:
            output_file = self.env_config_to_test.output_file or "/tmp/cpu_profile.prof"

        profiler_lib = (
            self.env_config_to_test.profiler_library
            or "/usr/lib/x86_64-linux-gnu/libprofiler.so.0"
        )

        # Build environment variables
        env_vars = [f"CPUPROFILE={output_file}"]

        if self.env_config_to_test.sampling_frequency:
            env_vars.append(
                f"CPUPROFILE_FREQUENCY={self.env_config_to_test.sampling_frequency}"
            )

        if self.env_config_to_test.use_realtime_signal:
            env_vars.append("CPUPROFILE_REALTIME=1")

        # Build the complete command
        env_string = " ".join(env_vars)
        return f"env LD_PRELOAD={profiler_lib} {env_string}"

    def update_environment(
        self,
        execution_environment: List["IExecutionEnvironment"],
        global_config: "GlobalConfig",
        plugin_manager: Optional["PluginManager"],
        services_managers: List[IServiceManager],
        test_config: "TestConfig",
    ) -> None:
        """Update environment for gperf CPU profiling execution.

        Args:
            execution_environment: Current execution environment
            global_config: Global configuration
            plugin_manager: Plugin manager instance
            services_managers: List of service managers
            test_config: Test configuration
        """
        # Add any gperf CPU-specific environment updates here
        self.logger.debug("Updated environment for gperf CPU profiling execution")
        pass
