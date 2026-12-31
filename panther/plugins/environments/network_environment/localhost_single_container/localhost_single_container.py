"""Localhost single-container network environment plugin."""

from typing import Dict, List, Optional, Sequence

from panther.config.core.models.network_resolution import NetworkResolutionContext
from panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin import (
    StagedDockerMixin,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_network_resolver import (
    LocalhostNetworkResolver,
)
from panther.plugins.environments.network_environment.localhost_single_container.single_container_monitor import (
    SingleContainerMonitor,
)

"""Localhost single container environment plugin - version.

This module provides a single container environment implementation
that uses the base class and mixins to eliminate code duplication.
"""

import logging
import os
import time
from pathlib import Path

from panther.config.core.models.environment import EnvironmentConfig
from panther.config.core.utils.sensitive_keys import secret_bearing_names
from panther.core.command_processor import masked_command_text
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
    _variables_as_written,
)
from panther.plugins.environments.network_environment.link_safe_copy import copy_folder
from panther.plugins.environments.network_environment.mixins import (
    ErrorHandlerMixin,
    StatusMonitorMixin,
    SubprocessExecutorMixin,
)
from panther.plugins.environments.network_environment.root_containers import (
    warn_that_the_container_runs_as_root,
)
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
)
from panther.plugins.services.services_interface import IServiceManager


# TODO: link these attributes to the environment config schema and the implementation
@register_plugin(
    plugin_type=PluginType.NETWORK_ENVIRONMENT,
    name="localhost_single_container",
    version="2.0.0",
    description="single container environment with reduced duplication",
    author="PANTHER Team",
    capabilities=["single_container", "fast_deployment", "local_testing"],
    external_dependencies=["docker"],
)
class LocalhostSingleContainerEnvironment(
    BaseNetworkEnvironment,
    StagedDockerMixin,  # Add this for Docker operations
    SubprocessExecutorMixin,
    ErrorHandlerMixin,
    StatusMonitorMixin,
    StandardOutputCollectorMixin,
    EnvironmentPluginEventMixin,
):
    """localhost single container environment using base class and mixins.

    This environment is designed to run a single container on localhost
    with minimal configuration and fast deployment capabilities.

    It first build the base image (services/Dockerfile) and tag it with the
    environment name and version. Then it generates a run script and a
    Dockerfile for the single container setup. The run script is responsible
    for starting the container with all necessary services and configurations.
    It also handles output collection and error management through mixins.
    The environment supports fast deployment and local testing, making it
    ideal for development workflows.
    """

    # Whether this launch's outputs were copied and registered, which needs the
    # container; the teardown removes it and collects once more after that
    _outputs_registered = False
    # The services reach each other on lo, which is the container's own
    _capture_interface = "lo"
    # The -v values of the certificate pair, for the services that read it
    _certificate_mounts: Sequence[str] = ()

    def __init__(
        self,
        env_config_to_test: EnvironmentConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ):
        """Initialize localhost single-container environment."""
        # First initialize all parent classes including StandardOutputCollectorMixin
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )
        # run.sh.jinja writes each environment value as Docker Compose's
        # entrypoint does; the Dockerfile gets its values already written so
        self.jinja_env.filters["export_text"] = _export_text

        # Explicitly ensure StandardOutputCollectorMixin is initialized
        # This ensures output_files dictionary is created
        if not hasattr(self, "output_files"):
            self.output_files = {}

        self.logger.debug(
            f"StandardOutputCollectorMixin initialized for localhost, output_files exists: {hasattr(self, 'output_files')}"
        )

        # Localhost specific configuration
        self.name = f"localhost_single_container_{env_sub_type}"
        self.env_name = self.name
        self.docker_version = "v1"
        self.base_image_name = self.name + self.docker_version
        # docker_name will be set in initialize() when test_config is available
        self._final_docker_name = None  # Cache the final docker name

        self.env_sub_type = env_sub_type
        self.env_type = env_type

        # Container process reference
        self.container_process = None

        # The container's links that the collections placed: the last one may
        # bring a file for the place of one
        self._placed_links: Dict[str, str] = {}

        # Initialize network resolver for placeholder resolution
        self.network_resolver = LocalhostNetworkResolver()

    def _get_safe_test_name(self) -> str:
        """Get a Docker-safe test name for container naming.

        Returns:
            str: Sanitized test name suitable for Docker container names
        """
        # Try to get test name from test_config if available
        if (
            hasattr(self, "test_config")
            and self.test_config
            and hasattr(self.test_config, "name")
        ):
            test_name = self.test_config.name
        else:
            # Fallback to env_sub_type if test_config not available
            test_name = getattr(self, "env_sub_type", "test")

        # Sanitize the name for Docker compatibility
        # Replace spaces and special characters with underscores
        safe_name = test_name.lower()
        safe_name = "".join(c if c.isalnum() else "_" for c in safe_name)

        # Remove consecutive underscores and trailing underscores
        safe_name = "_".join(filter(None, safe_name.split("_")))

        # Truncate if too long (Docker container names have limits)
        if len(safe_name) > 50:
            # A replay's number ends its name; it stays, and the test's name is cut
            ending = getattr(getattr(self, "test_config", None), "replay_ending", "")
            ending = ending.replace(" ", "_")
            safe_name = safe_name[: 50 - len(ending)].rstrip("_") + ending

        # Ensure it's not empty
        if not safe_name:
            safe_name = "test"

        return safe_name

    def prepare_environment(self) -> None:
        """Prepare localhost environment.

        Raises:
            RuntimeError: When a service is given the certificate pair and openssl
                cannot be run, fails, or does not end within 30 seconds.
            OSError: When the folder of that pair cannot be made or read.
            Exception: What the shared preparation raises, such as an OSError for
                a log folder that cannot be made.
        """
        if getattr(self.env_config_to_test, "enable_ipv6", False) is True:
            self.logger.warning(
                "enable_ipv6 is ignored by the localhost_single_container "
                "environment: only docker_compose enables IPv6"
            )
        for service in self.services_managers or []:
            network = getattr(
                getattr(service, "service_config_to_test", None), "network", None
            )
            mtu = getattr(network, "mtu", None)
            if isinstance(mtu, int) and not isinstance(mtu, bool):
                self.logger.warning(
                    f"network.mtu ({mtu}) of service {service.service_name} is "
                    "ignored by the localhost_single_container environment: "
                    "only docker_compose sets a service MTU"
                )

        # Use base implementation
        super().prepare()

        # Before the commands' paths are resolved and moved, and before an
        # image is built: a pair that cannot be made ends the set-up
        self._certificate_mounts = mounts_in_the_one_container(
            self.services_managers,
            self.output_dir,
            "localhost_single_container",
            self.logger,
        )

        # The preparation raised nothing: the plugin is set up
        self.plugin_setup = True
        self.logger.debug(
            "Localhost single container environment preparation completed successfully"
        )

    def generate_environment_services(
        self, paths: Dict[str, str], timestamp: str
    ) -> None:
        """Generate run script and Dockerfile for single container.

        Raises:
            ConfigurationException: The test declares an execution environment,
                which this environment cannot apply.
        """
        self.logger.info("Generating localhost single container configuration")

        # Ensure docker_name is set before building
        if not hasattr(self, "docker_name") or not self.docker_name:
            safe_test_name = self._get_safe_test_name()
            self.docker_name = f"localhost_{safe_test_name}"
            self.logger.debug(
                f"Set docker_name during generate phase: {self.docker_name}"
            )

        # The run.sh this environment renders applies no execution environment:
        # refuse a declared one before building this environment's image (the
        # test case's prepare_services has already built the service images).
        self.refuse_execution_environments()

        # Step 1: Build base service image using mixin
        base_image_tag = self.build_base_service_image(self.plugin_manager)
        self.logger.info(f"Base image tag: {base_image_tag}")

        # Step 2: Ensure all service images are available
        service_images = self.ensure_service_images_available(self.services_managers)
        self.logger.info(f"Service images available: {list(service_images.keys())}")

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

        # Collect service output patterns
        services_with_outputs = []
        for service in services_with_resolved_commands:
            service_data = {
                "service": service,
                "output_file_paths": {},
                "output_redirections": {},
            }

            # Get service-specific output file paths
            if hasattr(service, "get_output_file_paths"):
                service_data["output_file_paths"] = service.get_output_file_paths(
                    log_base_path="/app/logs/" + service.service_name
                )
                self.logger.debug(
                    f"Service {service.service_name} output paths: {service_data['output_file_paths']}"
                )

            # Get standard redirections
            if hasattr(service, "get_standard_redirections"):
                service_data["output_redirections"] = (
                    service.get_standard_redirections()
                )
                self.logger.debug(
                    f"Service {service.service_name} redirections: {service_data['output_redirections']}"
                )

            services_with_outputs.append(service_data)

        # The environment names of each service that neither script can export
        unexportable_names = {
            service.service_name: _names_a_shell_cannot_export(
                service,
                self._run_environment(service),
                self.logger,
                left_out_by="run.sh",
                of_its_own=", and so does the build of the image",
            )
            for service in services_with_resolved_commands
        }

        # run.sh traces its exports, so the copies of the container's log hide the
        # variables that take in a secret from another one
        for service in services_with_resolved_commands:
            commands = service.run_cmd if isinstance(service.run_cmd, dict) else {}
            self.secret_bearing = self.secret_bearing | secret_bearing_names(
                _variables_as_written(service, self._run_environment(service), commands)
            )

        # Step 3: Generate run.sh script with proper parameters
        self.generate_from_template(
            template_name="run.sh.jinja",
            paths=paths,
            timestamp=timestamp,
            rendered_out_file=str(self.rendered_services_network_config_file_path),
            out_file=str(self.services_network_config_file_path),
            additional_param={
                "container_name": self.docker_name,
                "services": services_with_resolved_commands,
            },
            services_with_outputs=services_with_outputs,
            unexportable_names=unexportable_names,
        )

        # Make run script executable
        os.chmod(self.rendered_services_network_config_file_path, 0o755)

        # Step 4: Generate Dockerfile with base_image properly set
        self.generate_from_template(
            template_name="Dockerfile.experience.jinja",
            paths=paths,
            timestamp=timestamp,
            rendered_out_file=str(self.rendered_services_network_docker_file_path),
            out_file=str(self.services_network_docker_file_path),
            additional_param={
                "base_image": base_image_tag,  # Now properly set from mixin!
                "services": services_with_resolved_commands,
                "service_images": service_images,  # Add mapping for FROM instructions
            },
            build_exports={
                service.service_name: {
                    key: _export_text(value)
                    for key, value in (
                        getattr(service, "environments", None) or {}
                    ).items()
                    if key not in unexportable_names[service.service_name]
                }
                for service in services_with_resolved_commands
            },
        )

        # Step 5: Verify Dockerfile was generated correctly
        if not self.verify_dockerfile_ready(
            self.rendered_services_network_docker_file_path
        ):
            raise RuntimeError(
                "Generated Dockerfile is invalid (empty FROM instructions)"
            )

        # Step 6: Build final environment image using mixin. It holds this test's
        # compiled files and the teardown removes it, so each test builds its own
        # Store the image name we're building
        self._final_docker_name = self.docker_name
        self.build_environment_image(
            dockerfile_path=self.rendered_services_network_docker_file_path,
            image_name=f"{self.docker_name}:latest",
        )
        self.logger.info(f"Built Docker image with name: {self.docker_name}:latest")

        self.logger.info("Generated localhost configuration files successfully")

    @staticmethod
    def _run_environment(service: IServiceManager) -> Dict[str, str]:
        """Return the environment of a service's run command, empty for none."""
        commands = service.run_cmd if isinstance(service.run_cmd, dict) else {}
        return (commands.get("run_cmd") or {}).get("environment") or {}

    def launch_environment_services(self) -> None:
        """Launch single container with all services."""
        self.logger.info("Launching localhost single container")
        self._outputs_registered = False

        # Use the same docker name that was used during build
        if hasattr(self, "_final_docker_name") and self._final_docker_name:
            self.docker_name = self._final_docker_name
            self.logger.debug(
                f"Using cached docker name from build phase: {self.docker_name}"
            )

        # Prepare volumes
        volumes = [
            f"{self.output_dir.absolute()}:/output",
            f"{self.log_dirs.absolute()}:/logs",
            *self._certificate_mounts,
        ]

        # A mapping would only take a port of the computer, or stop the test
        # when another program has it
        ports = [
            f"{service.service_name} ({', '.join(service.ports)})"
            for service in self.services_managers
            if getattr(service, "ports", None)
        ]
        if ports:
            self.logger.info(
                "Localhost publishes no port on this computer: these ports have "
                "no effect: %s",
                ", ".join(ports),
            )

        warn_that_the_container_runs_as_root(
            self._get_user_mapping_config(), "Localhost", self.logger
        )

        # No network is named: the container gets one of its own, so its lo
        # carries no packets of the computer's other programs
        docker_run_cmd = self.get_environment_docker_run_command(
            image_name=f"{self.docker_name}:latest",
            container_name=self.docker_name,
            command="/output/run.sh",
            volumes=volumes,
            detach=True,
            remove=False,  # Don't auto-remove so we can collect logs
        )

        result = self.execute_command(
            command=docker_run_cmd,
            timeout=60,
            log_prefix="docker_run",
        )

        self.logger.info(f"Container started: {self.docker_name} (user: root)")

    def deploy_services(self) -> bool:
        """Deploy and monitor services in container with optional non-blocking monitoring."""
        # Access configuration to determine monitoring mode
        # Handle case where env_config_to_test is None
        if self.env_config_to_test is None:
            from panther.config.core.models.environment import EnvironmentConfig

            self.env_config_to_test = EnvironmentConfig()
            self.logger.warning(
                "env_config_to_test was None, initialized with default configuration"
            )

        enable_background = self.env_config_to_test.enable_background_monitoring
        self.logger.info(
            f"Container deployment monitoring enabled: {enable_background}"
        )

        if not enable_background:
            # Use existing blocking monitoring for backward compatibility
            self.logger.info(
                "Using blocking container monitoring (backward compatibility mode)"
            )
            return self._deploy_services_blocking()
        else:
            # Use new non-blocking monitoring
            self.logger.info(
                "Using non-blocking container monitoring with background monitoring"
            )
            return self._deploy_services_non_blocking()

    def _deploy_services_blocking(self) -> bool:
        """Original blocking deployment - monitor container before returning."""
        self.logger.info("Deploying services in localhost container (blocking mode)")

        # Monitor container status
        if not self.monitor_docker_container(
            container_name=self.docker_name,
            timeout=self.timeout,
        ):
            self.logger.error("Container failed to start properly")
            return False

        # Check for early termination
        if self._check_early_termination():
            self.logger.warning("Services terminated early")
            self.notify_experiment_early_finish(
                reason="Services terminated unexpectedly",
                details={"container_name": self.docker_name},
            )
            return False

        # Register service outputs now that services are ready
        if hasattr(self, "register_service_outputs"):
            self.logger.info("Registering service outputs...")
            self.register_service_outputs(
                self.services_managers,
                lambda service_name: self._get_service_log_directory(service_name),
            )
            self.logger.info(
                f"Registered outputs for {len(self.services_managers)} services"
            )

        self.logger.info("Services deployed successfully")
        return True

    def _deploy_services_non_blocking(self) -> bool:
        """Non-blocking deployment - start background monitoring and return quickly."""
        self.logger.info("Checking container status (non-blocking mode)")

        config = self.env_config_to_test

        # Handle case where env_config_to_test is None - create default config
        if config is None:
            from panther.config.core.models.environment import EnvironmentConfig

            config = EnvironmentConfig()
            self.logger.warning(
                "env_config_to_test was None, using default environment configuration"
            )

        # Quick initial check - wait briefly for container to start
        monitoring_interval = self.env_config_to_test.monitoring_interval_seconds
        initial_wait = min(5, monitoring_interval)
        self.logger.info(
            f"Waiting {initial_wait} seconds for initial container startup..."
        )
        time.sleep(initial_wait)

        # Do a quick check to see if container started
        result = self.execute_docker_command(
            docker_args=["ps", "-q", "-f", f"name=^{self.docker_name}$"],
            check=False,
        )

        if not result.stdout.strip():
            self.logger.error("Container failed to start")
            return False

        # Start background monitoring for the container
        self.background_monitor = SingleContainerMonitor(self, self.docker_name, config)
        self.background_monitor.start_monitoring()

        self.logger.info(
            f"Started background monitoring for container: {self.docker_name}"
        )

        # Register service outputs (even if services are still starting)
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
        """Return the service-specific log directory path.

        Always returns ``<output_dir>/logs/<service_name>`` (directory may
        not exist yet on disk).
        """
        service_dir = Path(self.output_dir) / "logs" / service_name
        return service_dir

    def collect_outputs(self) -> Dict[str, str]:
        """Collect the test's outputs once its wait is over.

        The first call copies them out of the container, since the grading comes
        before the teardown. A later call, as the teardown's once the container
        is removed, collects what was copied.

        Returns:
            Dictionary mapping output type to file path
        """
        if not self._outputs_registered:
            self._perform_final_output_registration()
        return super().collect_outputs()

    def _perform_final_output_registration(self) -> None:
        """Copy the outputs out of the container and register them."""
        self._outputs_registered = True
        self.logger.info(
            "Performing final output registration for localhost container..."
        )

        # Wait for final writes to complete
        time.sleep(2)

        # Copy any additional files from running container to host
        self._copy_container_outputs_to_host()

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
        """Copy any remaining outputs from container to host directories.

        The container has the host's folders mounted and can leave links there:
        an output whose place is a link, or lies below one, is not copied, and
        a WARNING names it.
        """
        if not hasattr(self, "services_managers"):
            return

        self.logger.debug("Copying final outputs from localhost container to host...")

        try:
            # /app/logs holds one folder per service, as the host's logs folder does
            result = copy_folder(
                lambda command: self.execute_command(
                    command=command, timeout=30, log_prefix="copy_outputs", check=False
                ),
                self.docker_name,
                "/app/logs",
                Path(self.output_dir),
                "logs",
                self.logger,
                self._placed_links,
            )

            if result.returncode == 0:
                self.logger.debug("Successfully copied the container's outputs")
            else:
                self.logger.debug("No additional outputs to copy")

        except Exception as e:
            self.logger.debug(f"Could not copy the container's outputs: {e}")

    def _log_actual_output_files(self) -> None:
        """Log what output files actually exist on the host."""
        self.logger.debug("=== Actual Output Files Analysis ===")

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
        """Perform localhost specific teardown with background monitor cleanup."""
        self.logger.info("Tearing down localhost container")

        # Perform final output registration before container teardown
        if hasattr(self, "services_managers"):
            self._perform_final_output_registration()

        # Stop background monitoring if active
        if hasattr(self, "background_monitor") and self.background_monitor:
            self.logger.info("Stopping background container monitoring...")
            self.background_monitor.stop_monitoring()
            self.background_monitor = None

        # Stop and remove container
        self.safe_docker_cleanup(self.docker_name)

        # Clean up any remaining resources
        NetworkEnvironmentUtils.cleanup_docker_resources(
            prefix=self.network_name,
            remove_volumes=True,
            remove_networks=True,
        )

    # Remove _build_container_image as it's now handled by the mixin's build_environment_image

    def _check_early_termination(self) -> bool:
        """Check if services terminated early."""
        # Check container status
        result = self.execute_docker_command(
            docker_args=["ps", "-q", "-f", f"name={self.docker_name}"],
            check=False,
        )

        # If container is not running, check exit status
        if not result.stdout.strip():
            exit_result = self.execute_docker_command(
                docker_args=[
                    "ps",
                    "-a",
                    "-f",
                    f"name={self.docker_name}",
                    "--format",
                    "{{.Status}}",
                ],
                check=False,
            )

            if "Exited" in exit_result.stdout:
                return True

        return False

    def _do_deploy_services(self) -> None:
        """Implementation of service deployment for localhost single container."""
        if not self.deploy_services():
            raise RuntimeError("Failed to deploy localhost container services")

    def _do_teardown_environment(self) -> None:
        """Implementation of environment teardown for localhost single container."""
        self._teardown_environment()

    def initialize(self, test_config, output_dir, event_manager, global_config):
        """Initialize the localhost single container environment."""
        # Define localhost specific paths
        # Both files should be in the output directory to avoid writing to project root
        self.output_dir = Path(output_dir)
        self.log_dirs = Path(self.output_dir) / "logs"
        self.event_manager = event_manager
        self.services_network_config_file_path = (
            Path(self.output_dir).absolute() / "run.generated.sh"
        )
        self.rendered_services_network_config_file_path = (
            Path(self.output_dir).absolute() / "run.sh"
        )

        self.services_network_docker_file_path = (
            Path(self.output_dir).absolute() / "Dockerfile.generated"
        )
        self.rendered_services_network_docker_file_path = (
            Path(self.output_dir).absolute() / "Dockerfile"
        )
        # Always set test_config and global_config (override any existing values)
        self.test_config = test_config
        self.global_config = global_config

        # Set docker_name now that test_config is available
        # Generate Docker-safe name based on test name
        safe_test_name = self._get_safe_test_name()
        self.docker_name = f"localhost_{safe_test_name}"

    def handle_event(self, event):
        """Handle events for localhost single container environment."""
        # Localhost container doesn't need special event handling beyond base class
        pass

    def is_network_environment(self):
        """Returns True since this is a network environment plugin."""
        return True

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

    def _resolve_network_placeholders_in_commands(
        self, commands: Dict[str, List[str]], service: IServiceManager
    ) -> Dict[str, List[str]]:
        """Resolve network placeholders in service commands for localhost environment.

        Args:
            commands: Dictionary of command lists by phase
            service: Service manager instance

        Returns:
            Commands with network placeholders resolved
        """
        try:
            # Register all services with the network resolver for consistent indexing
            service_names = [s.service_name for s in self.services_managers]
            self.network_resolver.register_services(service_names)

            # Create resolution context
            service_managers = {s.service_name: s for s in self.services_managers}
            context = self.network_resolver.create_resolution_context(
                "localhost_single_container", service_managers
            )

            # Populate service network information
            self.network_resolver.populate_service_network_info(context)

            resolved_commands = self._resolve_placeholders_in_phases(commands, context)

            self.logger.debug(
                f"Resolved network placeholders for localhost service {service.service_name}"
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
                    "Resolved localhost command: %s -> %s",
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

    def _get_service_ip(self, service_name: str) -> str:
        """Get the IP address for a service in localhost single container environment.

        In a localhost single container environment, all services run in the same container
        and communicate via the loopback interface.

        Args:
            service_name: Name of the service to get IP address for

        Returns:
            str: Always returns "127.0.0.1" for localhost environment
        """
        return "127.0.0.1"
