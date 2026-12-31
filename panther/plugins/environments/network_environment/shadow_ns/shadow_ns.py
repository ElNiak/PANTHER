"""Shadow NS network environment plugin - version.

This module provides a Shadow network simulator environment implementation
that uses the base class and mixins to eliminate code duplication.
"""

import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from panther.config.core.models.environment import EnvironmentConfig
from panther.config.core.models.network_resolution import NetworkResolutionContext
from panther.core.command_processor import masked_command_text
from panther.core.docker_builder.caching.docker_image_cache import PANTHER_PROJECT_LABEL
from panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin import (
    StagedDockerMixin,
)
from panther.core.exceptions.fast_fail import ConfigurationException
from panther.core.observer.management.event_manager import EventManager
from panther.core.outputs.output_environment_mixins import StandardOutputCollectorMixin
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.environments.environment_event_methods import (
    EnvironmentPluginEventMixin,
)
from panther.plugins.environments.network_environment.base_network_environment import (
    BaseNetworkEnvironment,
)
from panther.plugins.environments.network_environment.certificate_pair import (
    mounts_in_the_one_container,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (
    _export_text,
    _names_a_shell_cannot_export,
    _yaml_text,
)
from panther.plugins.environments.network_environment.link_safe_copy import (
    RefusedPlaceError,
    copy_folder,
    names_below,
    opener_below,
)
from panther.plugins.environments.network_environment.mixins import (
    ErrorHandlerMixin,
    StatusMonitorMixin,
    SubprocessExecutorMixin,
)
from panther.plugins.environments.network_environment.root_containers import (
    HandBack,
    warn_that_the_container_runs_as_root,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_network_resolver import (
    ShadowNetworkResolver,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_simulation_monitor import (
    ENDED_STATES,
    ShadowSimulationMonitor,
)
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
)
from panther.plugins.services.services_interface import IServiceManager


@register_plugin(
    plugin_type=PluginType.NETWORK_ENVIRONMENT,
    name="shadow_ns",
    version="2.0.0",
    description="Shadow network simulator environment with reduced duplication",
    author="PANTHER Team",
    capabilities=["network_simulation", "deterministic_testing", "scalability_testing"],
    external_dependencies=["docker", "shadow>=2.0"],
)
class ShadowNsEnvironment(
    BaseNetworkEnvironment,
    StagedDockerMixin,
    SubprocessExecutorMixin,
    ErrorHandlerMixin,
    StatusMonitorMixin,
    StandardOutputCollectorMixin,
    EnvironmentPluginEventMixin,
):
    """Shadow NS environment using base class and mixins.

    This implementation reduces code duplication from 305 lines to ~100 lines
    by leveraging shared functionality from the base class and mixins.
    """

    # Whether this launch's outputs were copied out of the container: they are
    # copied once, so the files kept are the ones the test was graded on
    _outputs_registered = False
    # Why the simulation's end completed the test, None while it has not
    _completion_reason: Optional[str] = None
    # The -v values of the certificate pair, for the services that read it
    _certificate_mounts: Sequence[str] = ()
    # The simulator's own image, once the launch has built or found it
    _simulator_image = ""

    def __init__(
        self,
        env_config_to_test: EnvironmentConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ):
        """Initialize Shadow NS environment."""
        # First initialize all parent classes including StandardOutputCollectorMixin
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )

        self.jinja_env.filters["yaml_text"] = _yaml_text

        # Explicitly ensure StandardOutputCollectorMixin is initialized
        # This ensures output_files dictionary is created
        if not hasattr(self, "output_files"):
            self.output_files = {}

        self.logger.debug(
            f"StandardOutputCollectorMixin initialized for shadow_ns, output_files exists: {hasattr(self, 'output_files')}"
        )

        # Shadow specific configuration
        self.name = f"shadow_ns_{env_sub_type}"
        self.env_name = self.name
        self.docker_version = "v1"
        self.docker_name = "shadow_ns"

        self.env_type = env_type
        self.env_sub_type = env_sub_type

        # Shadow specific attributes
        self.shadow_config = self._get_shadow_config()
        self.simulation_duration = self.shadow_config.get("duration", "300s")
        self.network_topology = self.shadow_config.get("topology", "simple")

        self._hand_back = HandBack(self.logger)

        # Shadow process reference
        self.shadow_process = None

        # Initialize network resolver for placeholder resolution
        self.network_resolver = ShadowNetworkResolver()

    def prepare_environment(self) -> None:
        """Prepare Shadow NS environment.

        Raises:
            ConfigurationException: When the test declares an execution
                environment that this environment lists as incompatible.
            RuntimeError: When a service is given the certificate pair and openssl
                cannot be run, fails, or does not end within 30 seconds.
            OSError: When a folder of the test cannot be made: a service's log
                folder, the pair's or one of Shadow's own. Also when the pair's
                cannot be read.
            Exception: What else the shared preparation raises.
        """
        if incompatible := [
            name
            for name in (
                getattr(execution_env, "env_sub_type", None)
                or type(execution_env).__name__
                for execution_env in self.execution_environment or []
            )
            if name in self.env_config_to_test.incompatibility
        ]:
            listed = ", ".join(self.env_config_to_test.incompatibility)
            raise ConfigurationException(
                message=(
                    f"Test {getattr(self.test_config, 'name', None)!r} declares "
                    f"execution environments {', '.join(incompatible)}, which the "
                    f"{self.env_sub_type} network environment lists as "
                    f"incompatible (incompatibility: {listed}): remove them from "
                    "the test's execution_environment, or run it under "
                    "docker_compose"
                ),
                config_file="",
                field="execution_environment",
                validation_error=(
                    f"{self.env_sub_type} is incompatible with "
                    f"{', '.join(incompatible)}; incompatibility: {listed}"
                ),
            )
        if getattr(self.env_config_to_test, "enable_ipv6", False) is True:
            self.logger.warning(
                "enable_ipv6 is ignored by the shadow_ns environment: "
                "only docker_compose enables IPv6"
            )
        for service in self.services_managers or []:
            network = getattr(
                getattr(service, "service_config_to_test", None), "network", None
            )
            mtu = getattr(network, "mtu", None)
            if isinstance(mtu, int) and not isinstance(mtu, bool):
                self.logger.warning(
                    f"network.mtu ({mtu}) of service {service.service_name} is "
                    "ignored by the shadow_ns environment: only docker_compose "
                    "sets a service MTU"
                )

        # Use base implementation
        super().prepare()

        # Before the commands' paths are resolved and moved, and before an
        # image is built: a pair that cannot be made ends the set-up
        self._certificate_mounts = mounts_in_the_one_container(
            self.services_managers,
            self.output_dir,
            "shadow_ns",
            self.logger,
        )

        # Create Shadow-specific directories
        shadow_dirs = ["shadow-data", "shadow-results", "shadow-hosts"]
        for dir_name in shadow_dirs:
            dir_path = self.output_dir / dir_name
            dir_path.mkdir(exist_ok=True)

        # The preparation raised nothing: the plugin is set up
        self.plugin_setup = True
        self.logger.debug("Shadow NS environment preparation completed successfully")

    def generate_environment_services(
        self, paths: Dict[str, str], timestamp: str
    ) -> None:
        """Generate Shadow configuration files.

        Raises:
            ConfigurationException: The test declares an execution environment,
                which this environment cannot apply.
        """
        self.logger.info("Generating Shadow NS configuration")

        # Add Shadow-specific paths
        paths.update(
            {
                "shadow_data": str(self.output_dir / "shadow-data"),
                "shadow_results": str(self.output_dir / "shadow-results"),
                "shadow_hosts": str(self.output_dir / "shadow-hosts"),
            }
        )

        # The Shadow config this environment renders applies no execution
        # environment: refuse a declared one before preparing any service.
        self.refuse_execution_environments()

        # Apply environment path adaptation and network resolution to all services before template generation
        services_with_resolved_commands = []
        for service in self.services_managers:
            # CRITICAL: Call adapt_environment_paths before network resolution
            # This ensures template variables like IS_APT_PATH are properly set
            if hasattr(service, "adapt_environment_paths"):
                # Determine architecture mode from service configuration
                use_system_models = self._determine_architecture_mode(service)
                self.logger.debug(
                    f"Calling adapt_environment_paths for {service.service_name} with use_system_models={use_system_models}"
                )

                # Get current environment variables to pass to adaptation
                service_env_vars = {}
                if hasattr(service, "environments") and service.environments:
                    service_env_vars.update(service.environments)
                elif (
                    hasattr(service, "environment_variables")
                    and service.environment_variables
                ):
                    service_env_vars.update(service.environment_variables)

                # Call the service's path adaptation method
                try:
                    service.adapt_environment_paths(service_env_vars, use_system_models)
                    self.logger.debug(
                        f"Successfully adapted environment paths for {service.service_name}"
                    )

                    # Update the service's environment variables with adapted values
                    if hasattr(service, "environments"):
                        service.environments.update(service_env_vars)
                    elif hasattr(service, "environment_variables"):
                        service.environment_variables.update(service_env_vars)

                except Exception as e:
                    self.logger.warning(
                        f"Failed to adapt environment paths for {service.service_name}: {e}"
                    )
            # Finalize commands to ensure latest implementation is used
            finalized_commands = (
                service.finalize_commands()
                if hasattr(service, "finalize_commands")
                else service.run_cmd
            )
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "Service %s commands before network resolution: %s",
                    service.service_name,
                    masked_command_text(finalized_commands),
                )

            # Apply network resolution to commands
            if isinstance(finalized_commands, dict):
                resolved_commands = self._resolve_network_placeholders_in_commands(
                    finalized_commands, service
                )
                # Update service with resolved commands
                service.run_cmd = resolved_commands
            elif isinstance(finalized_commands, (list, str)):
                # Handle simple command formats by wrapping in dict
                wrapped_commands = {
                    "main": (
                        finalized_commands
                        if isinstance(finalized_commands, list)
                        else [finalized_commands]
                    )
                }
                resolved_commands = self._resolve_network_placeholders_in_commands(
                    wrapped_commands, service
                )
                # Extract resolved commands back
                service.run_cmd = resolved_commands.get("main", finalized_commands)

            services_with_resolved_commands.append(service)
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "Service %s commands after network resolution: %s",
                    service.service_name,
                    masked_command_text(service.run_cmd),
                )

        # Generate Shadow configuration
        self.generate_from_template(
            template_name="shadow-template.jinja",
            paths=paths,
            timestamp=timestamp,
            rendered_out_file=str(self.rendered_services_network_config_file_path),
            out_file=str(self.services_network_config_file_path),
            additional_param={
                "simulation_duration": self.simulation_duration,
                "network_topology": self.network_topology,
                "services": self._prepare_shadow_services(),
                "network_config": self._get_network_config(),
                "network_graph_type": self.env_config_to_test.network.graph.type,
                "network_graph_gml": self.env_config_to_test.network.graph_gml(),
                "stop_time": self.env_config_to_test.general.stop_time,
                "model_unblocked_syscall_latency": (
                    self.env_config_to_test.general.model_unblocked_syscall_latency
                ),
            },
            # Shadow gives a program its variables as written, so a value that
            # names another variable is expanded here
            resolve_environment=self.resolve_environment_variables,
        )

        self.logger.info("Generated Shadow NS configuration files")

    def launch_environment_services(self) -> None:
        """Launch Shadow network simulator and, unless it is off, its monitor.

        Raises:
            RuntimeError: The simulator's image cannot be built, or the container
                is not there once started.
            DockerComposeException: The test's image cannot be built, or the
                container cannot be started.
        """
        self.logger.info("Launching Shadow NS environment")
        self._outputs_registered = False
        self._completion_reason = None
        # The base class sets it once and has no way of its own to clear it
        self._early_termination_requested = False

        # The simulator's own image is kept between tests. The image the
        # container starts also holds this test's programs: it is built at each
        # test, and the teardown removes it.
        self._simulator_image = self._build_shadow_image()
        self._build_test_image(self._simulator_image)

        # Docker container name is already set in __init__
        # self.docker_name = "shadow_ns"

        # Run Shadow container
        shadow_run_cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            self.docker_name,
            # The label PANTHER's cleanups select by, as every container it starts
            "--label",
            f"{PANTHER_PROJECT_LABEL}={self.docker_name}",
            "--privileged",  # Required for Shadow NS
            "--cap-add=SYS_PTRACE",  # Required for ptrace
            # Shadow's documentation asks for a larger /dev/shm than Docker's 64 MB.
            # The size is only a limit, nothing is reserved. It also asks to disable
            # seccomp, which --privileged already does
            "--shm-size=1024g",
        ]

        warn_that_the_container_runs_as_root(
            self._get_user_mapping_config(), "Shadow", self.logger
        )

        # Add volume mounts; Docker reads a relative host path as a volume's name
        output_dir = Path(self.output_dir).absolute()
        config_name = self.rendered_services_network_config_file_path.name
        shadow_run_cmd.extend(
            [
                "-v",
                f"{output_dir}:/output",
                "-v",
                f"{Path(self.log_dirs).absolute()}:/logs",
                "-v",
                f"{output_dir}/shadow-data:/data",
                "-v",
                f"{output_dir}/shadow-results:/results",
                *(word for mount in self._certificate_mounts for word in ("-v", mount)),
                self.docker_name,
                "/bin/bash",
                "-c",
                # exec: the container ends with the simulator's own exit code
                "exec shadow --data-directory /results/shadow.data "
                f"/output/{config_name} > /results/shadow.log 2>&1",
            ]
        )

        result = self.execute_command(
            command=shadow_run_cmd,
            timeout=60,
            log_prefix="shadow_run",
        )

        self.logger.info(
            f"Shadow NS container started: {self.docker_name} (user: root)"
        )

        # Nothing calls deploy_services after a launch, so the monitor, which
        # ends the test's wait with the simulation, starts here
        if getattr(self.env_config_to_test, "enable_background_monitoring", True):
            if not self._deploy_services_non_blocking():
                raise RuntimeError("Shadow container failed to start")

    def _build_test_image(self, simulator_image: str) -> None:
        """Build the image of this test: the simulator and the services' files.

        Each service is prepared and compiled in a stage of its own image; the
        last stage is the simulator's image with every service's files copied
        in. The Dockerfile is kept in the test's output folder.

        Args:
            simulator_image: Tag of the simulator's image, which the last stage
                starts from.

        Raises:
            DockerComposeException: The build fails.
        """
        build_exports = {}
        for service in self.services_managers:
            # The simulator hands a program its variables without a shell, so
            # only the build leaves a name out
            left_out = _names_a_shell_cannot_export(
                service,
                {},
                self.logger,
                left_out_by="the build of the test's image",
            )
            build_exports[service.service_name] = {
                key: _export_text(value)
                for key, value in (getattr(service, "environments", None) or {}).items()
                if key not in left_out
            }

        dockerfile = Path(self.output_dir).absolute() / "Dockerfile"
        self.generate_from_template(
            template_name="Dockerfile.experience.jinja",
            paths={},
            timestamp="",
            rendered_out_file=str(dockerfile),
            out_file=str(dockerfile.with_suffix(".generated")),
            additional_param={"simulator_image": simulator_image},
            build_exports=build_exports,
        )
        self.build_environment_image(
            dockerfile_path=dockerfile, image_name=f"{self.docker_name}:latest"
        )

    def container_state(self) -> Optional[Tuple[str, int]]:
        """Return the simulator container's status and exit code.

        Returns:
            Docker's status, such as ``running`` or ``exited``, and the exit
            code, which Docker gives as 0 while the container runs. The status
            is ``missing``, with the code 0, when Docker has no such container.
            None when the state cannot be read.
        """
        try:
            result = self.execute_command(
                [
                    "docker",
                    "inspect",
                    # The test's image has the container's name
                    "--type",
                    "container",
                    "--format",
                    "{{.State.Status}} {{.State.ExitCode}}",
                    self.docker_name,
                ],
                timeout=10,
                check=False,
            )
            if result.returncode and re.search(
                "no such (container|object)", result.stderr, re.IGNORECASE
            ):
                return "missing", 0
            status, code = result.stdout.split()
            return status, int(code)
        except Exception as e:
            self.logger.debug(f"Could not read the simulation's state: {e}")
            return None

    def end_wait_on_completion(self, reason: str) -> None:
        """End the test's wait because the simulation finished, sending no error.

        A failure still ends the wait through ``request_early_termination``,
        which sends an ``early_termination`` environment error.

        Args:
            reason: Why the wait ends.
        """
        self._completion_reason = reason

    def should_terminate_early(self) -> bool:
        """Whether the test's wait ends now.

        Returns:
            True once the simulation completed the test (see
            :meth:`end_wait_on_completion`) or an early termination was
            requested.
        """
        return self._completion_reason is not None or super().should_terminate_early()

    def collect_outputs(self) -> Dict[str, str]:
        """Collect the test's outputs once its wait is over.

        The first call reads how the simulation ended, with what its log gained
        since the monitor's last check, and copies the outputs out of the
        container, since the grading comes before the teardown. A later call, as
        the teardown's once the container is removed, collects what was copied.

        Returns:
            Dictionary mapping output type to file path
        """
        if self._outputs_registered:
            return super().collect_outputs()

        monitor = getattr(self, "background_monitor", None)
        if monitor:
            monitor.stop_monitoring()
        state = self.container_state()
        if monitor:
            monitor._check_simulation_progress(
                ended=state is not None and state[0] in ENDED_STATES
            )
        if state is None:
            self.logger.warning(
                "The Shadow container's state could not be read: the outputs are "
                "collected without knowing how the simulation ended"
            )
        elif state[0] not in ENDED_STATES:
            self.logger.warning(
                "The test's wait is over and the Shadow simulation has not ended: "
                f"its container is {state[0]}. Its outputs are collected as they are"
            )
        elif (state[0] == "missing" or state[1]) and (
            not super().should_terminate_early()
        ):
            # It ended after the monitor's last check, or without a monitor
            if monitor:
                monitor._handle_end(*state)
            elif state[0] == "missing":
                self.logger.error("The Shadow container is gone")
            else:
                self.logger.error(
                    f"Shadow simulation failed with exit code: {state[1]}"
                )
        self._perform_final_output_registration()
        return super().collect_outputs()

    def deploy_services(self) -> bool:
        """Deploy and monitor Shadow simulation with optional non-blocking monitoring."""
        # Access configuration to determine monitoring mode
        enable_background = getattr(
            self.env_config_to_test, "enable_background_monitoring", True
        )
        self.logger.info(f"Shadow simulation monitoring enabled: {enable_background}")

        if not enable_background:
            # Use existing blocking monitoring for backward compatibility
            self.logger.info(
                "Using blocking Shadow monitoring (backward compatibility mode)"
            )
            return self._deploy_services_blocking()
        else:
            # Use new non-blocking monitoring
            self.logger.info(
                "Using non-blocking Shadow monitoring with background monitoring"
            )
            return self._deploy_services_non_blocking()

    def _deploy_services_blocking(self) -> bool:
        """Original blocking deployment - monitor simulation before returning."""
        self.logger.info("Deploying Shadow NS simulation (blocking mode)")

        # Monitor Shadow container
        if not self.monitor_docker_container(
            container_name=self.docker_name,
            timeout=30,
        ):
            self.logger.error("Shadow container failed to start")
            return False

        # Monitor simulation progress
        if not self._monitor_simulation():
            self.logger.error("Shadow simulation failed")
            return False

        # Register service outputs now that simulation is ready
        if hasattr(self, "register_service_outputs"):
            self.logger.info("Registering service outputs...")
            self.register_service_outputs(
                self.services_managers,
                lambda service_name: self._get_service_log_directory(service_name),
            )
            self.logger.info(
                f"Registered outputs for {len(self.services_managers)} services"
            )

        self.logger.info("Shadow NS simulation deployed successfully")
        return True

    def _deploy_services_non_blocking(self) -> bool:
        """Non-blocking deployment - start background monitoring and return quickly."""
        self.logger.info("Starting Shadow NS simulation (non-blocking mode)")

        config = self.env_config_to_test

        # Quick initial check - wait briefly for container to start
        initial_wait = min(5, config.monitoring_interval_seconds)
        self.logger.info(
            f"Waiting {initial_wait} seconds for initial Shadow startup..."
        )
        time.sleep(initial_wait)

        # Check if container started
        result = self.execute_docker_command(
            # -a: a simulation that already ended did start
            docker_args=["ps", "-a", "-q", "-f", f"name=^{self.docker_name}$"],
            check=False,
        )

        if not result.stdout.strip():
            self.logger.error("Shadow container failed to start")
            return False

        # Get the Shadow process from container
        # In Docker mode, we monitor the container itself
        shadow_output_file = self.output_dir / "shadow-results" / "shadow.log"

        # Start background monitoring for the simulation
        self.background_monitor = ShadowSimulationMonitor(self, config)
        # For Docker-based Shadow, we pass None as process since we monitor the container
        self.background_monitor.start_monitoring(None, str(shadow_output_file))

        self.logger.info(f"Started background monitoring for Shadow simulation")

        # Register service outputs (even if simulation is still running)
        if hasattr(self, "register_service_outputs"):
            self.logger.info("Registering service outputs...")
            self.register_service_outputs(
                self.services_managers,
                lambda service_name: self._get_service_log_directory(service_name),
            )
            self.logger.info(
                f"Registered outputs for {len(self.services_managers)} services"
            )

        # Return True to allow experiment to proceed immediately
        return True

    def _get_service_log_directory(self, service_name: str) -> Path:
        """Shadow NS uses simulation-specific output directories.

        Check multiple possible locations in priority order.
        """
        # Priority order: service-specific > shadow-results > shared logs
        possible_dirs = [
            Path(self.output_dir) / "logs" / service_name,  # Service-specific
            Path(self.output_dir) / "shadow-results",  # Shadow results
            Path(self.output_dir) / "logs",  # Shared logs
        ]

        for log_dir in possible_dirs:
            if log_dir.exists():
                return log_dir

        # Return service-specific even if it doesn't exist (for creation)
        return possible_dirs[0]

    def _perform_final_output_registration(self) -> None:
        """Copy the outputs out of the container and register them."""
        self.logger.info(
            "Performing final output registration for Shadow NS simulation..."
        )

        # Wait for final writes to complete
        time.sleep(2)

        # Copy any additional files from running container to host
        self._copy_container_outputs_to_host()
        self._outputs_registered = True

        # Clear and re-register all service outputs
        self.output_files.clear()
        self.register_service_outputs(
            self.services_managers,
            lambda service_name: self._get_service_log_directory(service_name),
        )

        self.logger.info(
            f"Final registration completed for {len(self.services_managers)} services"
        )
        self._log_actual_output_files()

    def _copy_container_outputs_to_host(self) -> None:
        """Copy any remaining outputs from Shadow container to host directories.

        The container has the host's folders mounted and can leave links there:
        an output whose place is a link, or lies below one, is not copied, and
        a WARNING names it.
        """
        if not hasattr(self, "services_managers"):
            return

        self.logger.debug("Copying final outputs from Shadow container to host...")

        lost = "The services' outputs could not be copied out of the Shadow container"
        try:
            # Copy the services' outputs: each one's folder is /app/logs/<service>
            result = copy_folder(
                lambda command: self.execute_command(
                    command=command, timeout=30, log_prefix="copy_outputs", check=False
                ),
                self.docker_name,
                "/app/logs",
                Path(self.output_dir),
                "logs",
                self.logger,
            )

            if result.returncode == 0:
                self.logger.debug("Successfully copied the services' outputs")
            elif (self.container_state() or ("", 0))[0] == "missing":
                # As after a launch that failed
                self.logger.debug("No container to copy the services' outputs from")
            else:
                self.logger.warning(f"{lost}: {result.stderr.strip()}")

        except Exception as e:
            self.logger.warning(f"{lost}: {e}")

        self._write_runtime_logs()

    def _write_runtime_logs(self) -> None:
        """Write what each program printed to its service's log folder.

        A service whose logs cannot be written is named in a WARNING and the
        others are still written: the teardown comes through here too, and it
        goes on to remove the container. The container can leave links in the
        folders read and written here: none is followed, and one WARNING names
        each, with the services whose logs lack something for it.
        """
        refused: Dict[str, Set[str]] = {}
        for service in self.services_managers:
            try:
                self._write_runtime_logs_of(service, refused)
            except Exception as e:
                self.logger.warning(
                    f"The output of service {service.service_name} is not in its "
                    "logs: it stays under shadow-results/shadow.data/hosts"
                )
                self.logger.debug(f"Could not write {service.service_name}'s logs: {e}")
        for reason, names in refused.items():
            self.logger.warning(
                f"{reason}: it is left alone, and the logs of these services lack "
                f"output for it: {', '.join(sorted(names))}"
            )

    def _write_runtime_logs_of(
        self, service: IServiceManager, refused: Dict[str, Set[str]]
    ) -> None:
        """Write one service's standard output and error where the graders look.

        The simulator keeps them in a folder named as the simulated host, which
        shadow-template.jinja names after the service. Nothing is written for a
        program that left neither: a log that opens with the phase's line would
        say that the program started.

        Args:
            service: The service whose program ran on the host.
            refused: What stands in the way of a file and is not followed, each
                with the names of the services it concerns. Added to.
        """
        name = service.service_name
        output_dir = Path(self.output_dir)
        opener = opener_below(output_dir)
        host = (
            output_dir
            / "shadow-results/shadow.data/hosts"
            / name.replace("-", ".").replace("_", ".")
        )
        try:
            files = names_below(output_dir, host)
        except RefusedPlaceError as e:
            refused.setdefault(e.reason, set()).add(name)
            return
        except (FileNotFoundError, NotADirectoryError):
            # Where a folder stands there all the same, it was swapped while it was
            # opened: what the program printed is not known to be missing
            if host.is_dir():
                raise
            files = []
        except PermissionError:
            # This raises again where a folder above the host's is closed: what
            # the program printed is then not known to be missing
            host.lstat()
            files = []
        kept = {
            stream: [host / file for file in files if file.endswith(f".{stream}")]
            for stream in ("stdout", "stderr")
        }
        if not any(kept.values()):
            # Where the launch failed, no program was to run
            log_it = self.logger.warning if self.deployed else self.logger.debug
            log_it(f"The program of service {name} left no output")
            return
        redirections = service.get_standard_redirections()
        for stream, parts in kept.items():
            path = redirections.get(stream, f"/app/logs/runtime/{stream}.log")
            log = output_dir / "logs" / name / path.removeprefix("/app/logs/")
            # The line every environment's runtime logs open with; bytes, as the
            # program printed them
            printed = b"=== Starting RUNTIME phase ===\n"
            for part in parts:
                try:
                    with open(part, "rb", opener=opener) as file:
                        printed += file.read()
                except RefusedPlaceError as e:
                    refused.setdefault(e.reason, set()).add(name)
            try:
                with open(log, "wb", opener=opener) as file:
                    file.write(printed)
            except RefusedPlaceError as e:
                refused.setdefault(e.reason, set()).add(name)

    def _log_actual_output_files(self) -> None:
        """Log what output files actually exist on the host."""
        self.logger.debug("=== Actual Output Files Analysis (Shadow NS) ===")

        # Check shadow-results directory
        shadow_results_dir = Path(self.output_dir) / "shadow-results"
        if shadow_results_dir.exists():
            self.logger.debug("Shadow results directory:")
            try:
                files = list(shadow_results_dir.iterdir())
                self.logger.debug(f"  Files: {[f.name for f in files if f.is_file()]}")
            except Exception as e:
                self.logger.debug(f"  Error listing Shadow results: {e}")
        else:
            self.logger.debug("Shadow results directory does not exist")

        # Check service logs
        logs_dir = Path(self.output_dir) / "logs"
        if logs_dir.exists():
            for item in logs_dir.iterdir():
                if item.is_dir():
                    self.logger.debug(f"Service directory: {item.name}")
                    try:
                        files = list(item.iterdir())
                        self.logger.debug(
                            f"  Files: {[f.name for f in files if f.is_file()]}"
                        )
                    except Exception as e:
                        self.logger.debug(f"  Error listing files: {e}")
                elif item.is_file():
                    self.logger.debug(f"Root log file: {item.name}")
        else:
            self.logger.debug("Logs directory does not exist")

    def _teardown_environment(self) -> None:
        """Perform Shadow NS specific teardown with background monitor cleanup."""
        self.logger.info("Tearing down Shadow NS environment")

        # Perform final output registration before container teardown, for a test
        # that ended before its outputs were collected
        if hasattr(self, "services_managers") and not self._outputs_registered:
            self._perform_final_output_registration()

        # Stop background monitoring if active
        if hasattr(self, "background_monitor") and self.background_monitor:
            self.logger.info("Stopping background Shadow monitoring...")
            self.background_monitor.stop_monitoring()
            self.background_monitor = None

        # Collect Shadow results before teardown
        self._collect_shadow_results()

        # Stop and remove container
        self.safe_docker_cleanup(self.docker_name)

        # The simulator wrote its data as root in a folder of this computer. The
        # test's own image is gone with its container, the simulator's stays
        self._hand_back.run(
            f"{self.docker_name}-hand-back",
            Path(self.output_dir),
            ("shadow-results",),
            lambda: (self._simulator_image, None),
        )

        # Clean up Shadow resources
        NetworkEnvironmentUtils.cleanup_docker_resources(
            prefix=self.network_name,
            remove_volumes=True,
            remove_networks=True,
        )

    def _get_shadow_config(self) -> Dict[str, Any]:
        """Get Shadow-specific configuration from the typed environment config."""
        config = self.env_config_to_test
        return {
            "duration": config.general.stop_time,
            "topology": "simple",  # Default value since not in config
            "general": config.general.model_dump(),
            "experimental": config.experimental.model_dump(),
            "network": config.network.model_dump(),
            "hosts": config.hosts.model_dump(),
        }

    def _prepare_shadow_services(self) -> List[Dict[str, Any]]:
        """Prepare service configurations for Shadow."""
        shadow_services = []

        for service in self.services_managers:
            # Get service-specific output file paths
            output_file_paths = {}
            output_redirections = {}
            if hasattr(service, "get_output_file_paths"):
                output_file_paths = service.get_output_file_paths(log_base_path="/logs")
                self.logger.debug(
                    f"Service {service.service_name} output paths: {output_file_paths}"
                )

            # Get standard redirections
            if hasattr(service, "get_standard_redirections"):
                output_redirections = service.get_standard_redirections()
                self.logger.debug(
                    f"Service {service.service_name} redirections: {output_redirections}"
                )

            shadow_service = {
                "name": service.service_name,
                "type": getattr(service, "implementation_type", "unknown"),
                "protocol": getattr(service, "protocol_name", "unknown"),
                "role": service.role,
                "command": service.run_cmd if hasattr(service, "run_cmd") else {},
                "service": service,  # Include the service object
                "output_file_paths": output_file_paths,
                "output_redirections": output_redirections,
            }
            shadow_services.append(shadow_service)

        return shadow_services

    def _get_network_config(self) -> Dict[str, Any]:
        """Get network topology configuration."""
        return {
            "bandwidth": "1Gbit",
            "latency": "10ms",
            "jitter": "1ms",
            "packet_loss": "0.1%",
        }

    def _build_shadow_image(self) -> str:
        """Build the simulator's image when it is absent or a build is forced.

        A forced build happens once per experiment, as for the services' images:
        a later test or replay uses the image while Docker still has it.

        Returns:
            The image's tag, as the Docker builder names it.

        Raises:
            RuntimeError: The build fails.
        """
        # Import the docker builder
        from panther.core.docker_builder.docker_builder import DockerBuilder

        # Get the singleton docker builder instance
        # Respect global config for build_log_file setting
        build_log_file = (
            self.global_config.docker.log_docker_image_build
            if self.global_config and hasattr(self.global_config, "docker")
            else True  # fallback default
        )
        docker_builder = DockerBuilder.get_instance(
            build_log_file=build_log_file,
            global_config=self.global_config,
            experiment_context=getattr(self, "experiment_context", None),
        )

        # The platform is the one of the simulator's own Dockerfile: the builder's
        # own reading follows the last Dockerfile it worked on, a service's
        image_tag = docker_builder.generate_image_tag(
            impl_name=self.docker_name,
            version="latest",
            tag_version="latest",
            target_platform=docker_builder.get_effective_build_platform(
                self.services_network_docker_file_path
            ),
        )
        if (
            not self.global_config.docker.force_build_docker_image
            or DockerBuilder.was_built_this_session(image_tag)
        ) and docker_builder.image_exists(image_tag):
            self.logger.info(
                f"Shadow NS Docker image {image_tag} already exists, skipping build"
            )
            return image_tag

        self.logger.info("Building Shadow NS Docker image using docker_builder")

        # Build configuration for Shadow NS environment
        build_config = {
            "commit": "latest",
            "dependencies": {},
        }

        # Use docker_builder to build the image
        try:
            result = docker_builder.build_image(
                impl_name=self.docker_name,
                version="latest",
                dockerfile_path=self.services_network_docker_file_path,
                context_path=self.services_network_docker_file_path.parent,
                config=build_config,
                tag_version="latest",
                remove_dangling=True,
                image_tag=image_tag,
            )

            if result:
                self.logger.info(f"Successfully built Shadow NS Docker image: {result}")
                return result
            else:
                raise RuntimeError("Docker build returned None")

        except Exception as e:
            self.logger.error(f"Failed to build Shadow NS Docker image: {e}")
            raise RuntimeError(f"Shadow NS Docker image build failed: {e}") from e

    def _monitor_simulation(self) -> bool:
        """Monitor Shadow simulation progress."""
        # Check simulation status periodically
        return self.monitor_service_status(
            service_name="shadow_simulation",
            timeout=int(self.simulation_duration.rstrip("s")) + 60,
            ready_check=self._is_simulation_complete,
        ).is_healthy

    def _is_simulation_complete(self) -> bool:
        """Check if Shadow simulation is complete."""
        results_file = self.output_dir / "shadow-results" / "shadow.results"
        return results_file.exists()

    def _collect_shadow_results(self) -> None:
        """Collect Shadow simulation results, following no link among them."""
        self.logger.info("Collecting Shadow NS results")

        try:
            # Copy results from container
            copy_folder(
                lambda command: self.execute_command(command, timeout=60),
                self.docker_name,
                "/results",
                Path(self.output_dir),
                "shadow-results",
                self.logger,
            )
        except Exception as e:
            self.logger.error(f"Failed to collect Shadow results: {e}")

    # Required abstract method implementations from IEnvironmentPlugin

    def _do_deploy_services(self) -> None:
        """Implementation of service deployment for Shadow NS."""
        if not self.deploy_services():
            raise RuntimeError("Failed to deploy Shadow NS services")

    def _do_teardown_environment(self) -> None:
        """Implementation of environment teardown for Shadow NS."""
        self._teardown_environment()

    def initialize(self, test_config, output_dir, event_manager, global_config):
        """Initialize the Shadow NS environment."""
        self.output_dir = Path(output_dir)
        self.log_dirs = Path(output_dir) / "logs"
        self.event_manager = event_manager
        # Define Shadow specific paths
        # Both files should be in the output directory to avoid writing to project root
        self.services_network_config_file_path = (
            Path(self.output_dir).absolute() / "shadow.generated.yml"
        )
        self.rendered_services_network_config_file_path = (
            Path(self.output_dir).absolute() / "shadow.yml"
        )

        self.services_network_docker_file_path = Path(
            self._plugin_dir, self.env_type, self.env_sub_type, "Dockerfile"
        )
        if not hasattr(self, "test_config"):
            self.test_config = test_config
        if not hasattr(self, "global_config"):
            self.global_config = global_config

    def handle_event(self, event):
        """Handle events for Shadow NS environment."""
        # Shadow NS doesn't need special event handling beyond base class
        pass

    def is_network_environment(self):
        """Returns True since this is a network environment plugin."""
        return True

    def _get_service_ip(self, service_name: str) -> str:
        """Get IP address for a service in Shadow NS environment.

        Args:
            service_name: Name of the service

        Returns:
            IP address based on service role (11.0.0.1 for servers, 11.0.0.2 for clients)
        """
        return self.network_resolver.get_service_ip(
            service_name,
            self.network_resolver.create_resolution_context("shadow_ns", {}),
        )

    def _resolve_network_placeholders_in_commands(
        self, commands: Dict[str, List[str]], service: IServiceManager
    ) -> Dict[str, List[str]]:
        """Resolve network placeholders in service commands for Shadow NS environment.

        Args:
            commands: Dictionary of command lists by phase
            service: Service manager instance

        Returns:
            Commands with network placeholders resolved
        """
        try:
            # Register service roles with the network resolver for IP assignment
            service_roles = {}
            for s in self.services_managers:
                # Try to determine role from service manager
                role = "server"  # Default
                if hasattr(s, "role") and s.role:
                    role_name = getattr(s.role, "name", str(s.role)).lower()
                    role = "client" if "client" in role_name else "server"
                service_roles[s.service_name] = role

            self.network_resolver.register_service_roles(service_roles)

            # Create resolution context
            service_managers = {s.service_name: s for s in self.services_managers}
            context = self.network_resolver.create_resolution_context(
                "shadow_ns", service_managers
            )

            # Populate service network information
            self.network_resolver.populate_service_network_info(context)

            resolved_commands = self._resolve_placeholders_in_phases(commands, context)

            self.logger.debug(
                f"Resolved network placeholders for Shadow NS service {service.service_name}"
            )

            return resolved_commands

        except Exception as e:
            self.logger.warning(
                f"Failed to resolve network placeholders for {service.service_name}: {e}"
            )
            # Return original commands if resolution fails
            return commands

    def _resolve_placeholders_in_command(
        self, command: str, context: NetworkResolutionContext
    ) -> str:
        """Resolve network placeholders in a single command string.

        Args:
            command: Command string with potential placeholders
            context: Network resolution context

        Returns:
            Command string with placeholders resolved
        """
        if not self.network_resolver.parser.has_placeholders(command):
            return command

        try:
            # Get resolution results
            results = self.network_resolver.resolve_network_placeholders(
                command, context
            )

            # Apply substitutions
            resolved_command = command
            for result in results:
                placeholder, value = result.to_substitution_pair()
                resolved_command = resolved_command.replace(placeholder, value)

            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "Resolved Shadow NS command: %s -> %s",
                    masked_command_text(command),
                    masked_command_text(resolved_command),
                )
            return resolved_command

        except Exception as e:
            self.logger.warning(
                "Failed to resolve placeholders in command "
                f"'{masked_command_text(command)}': {e}"
            )
            return command

    def _determine_architecture_mode(self, service) -> bool:
        """Determine whether to use system models (APT architecture) based on service configuration.

        Args:
            service: Service manager instance

        Returns:
            bool: True for APT architecture, False for individual protocol architecture
        """
        # Check if service has explicit configuration for architecture mode
        if hasattr(service, "use_system_models"):
            return service.use_system_models

        # Check service configuration for APT indicators
        if hasattr(service, "service_config_to_test"):
            config = service.service_config_to_test

            # Look for APT-related configuration keys
            if hasattr(config, "use_apt_protocols") and config.use_apt_protocols:
                return True
            if hasattr(config, "protocol_path") and "apt/apt_protocols" in str(
                config.protocol_path
            ):
                return True

        # Check environment variables for APT indicators
        env_vars = {}
        if hasattr(service, "environments") and service.environments:
            env_vars = service.environments
        elif (
            hasattr(service, "environment_variables") and service.environment_variables
        ):
            env_vars = service.environment_variables

        # Look for APT path indicators in environment
        for key, value in env_vars.items():
            if isinstance(value, str):
                if "apt/apt_protocols" in value or "apt_protocols" in value:
                    return True

        # Default to individual protocol architecture (non-APT)
        self.logger.debug(
            f"No APT indicators found for {service.service_name}, using individual protocol architecture"
        )
        return False
