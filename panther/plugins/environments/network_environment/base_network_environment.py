"""Base Network Environment Implementation - PANTHER Plugin Architecture.

This module provides the foundational base class for all network environment implementations
in PANTHER, implementing shared functionality and defining the contract for network-based
protocol testing environments.

**Architecture Overview**:
The BaseNetworkEnvironment class serves as the foundation for all network environment plugins,
providing common functionality for container orchestration, network configuration, service
coordination, and lifecycle management. It implements the Template Method pattern where
concrete environments override specific behavior while inheriting shared infrastructure.

**Key Design Patterns**:
- **Template Method**: Base class defines workflow, subclasses implement specifics
- **Factory Pattern**: Service manager creation and configuration
- **Observer Pattern**: Event-driven status monitoring and coordination
- **Strategy Pattern**: Pluggable network resolution and monitoring strategies

**Network Environment Types**:
- **Docker Compose**: Container orchestration with service discovery
- **Localhost Single Container**: Simplified single-container testing
- **Shadow Network Simulation**: Deterministic network simulation
- **Kubernetes**: Cloud-native container orchestration (future)

**Core Responsibilities**:
- **Service Coordination**: Manage service managers across the network topology
- **Network Resolution**: Handle network address assignment and connectivity
- **Lifecycle Management**: Setup, monitoring, and teardown of network infrastructure
- **Output Collection**: Aggregate logs, metrics, and artifacts from network services
- **Configuration Processing**: Validate and process environment-specific configurations

**Integration Points**:
- **PluginManager**: Registration and discovery of environment plugins
- **ServiceManager**: Coordination with protocol implementation services
- **EventManager**: Network lifecycle event emission and handling
- **OutputCollector**: Centralized collection of environment artifacts

**Performance Characteristics**:
- **Setup Time**: 2-30 seconds depending on environment complexity
- **Resource Overhead**: 100MB-2GB RAM depending on service count
- **Network Latency**: <1ms (localhost) to 10-1000ms (simulated networks)
- **Scalability**: Supports 2-50 concurrent services per environment

**Thread Safety**: Thread-safe for concurrent service management operations
"""

import os
import shlex
import subprocess
import time
from abc import abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from omegaconf import OmegaConf

from panther.config.core.models.environment import NetworkEnvironmentConfig
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.service import ProtocolRole
from panther.core.command_processor import CommandProcessor
from panther.core.exceptions.fast_fail import PantherException
from panther.core.outputs.output_collector import IOutputCollector
from panther.core.utils.string_representation_mixin import StringRepresentationMixin

# EnvironmentPluginEventMixin is already inherited through INetworkEnvironment
from panther.plugins.environments.environment_event_methods import (
    failure_text,
    setup_failure_was_sent,
)
from panther.plugins.environments.network_environment.network_environment_interface import (
    INetworkEnvironment,
)
from panther.plugins.services.services_interface import IServiceManager

if TYPE_CHECKING:
    from panther.plugins.environments.execution_environment.execution_environment_interface import (
        IExecutionEnvironment,
    )
    from panther.plugins.plugin_manager import PluginManager


class BaseNetworkEnvironment(INetworkEnvironment, StringRepresentationMixin):
    """Base implementation of `INetworkEnvironment` using the Template Method pattern.

    Provides shared functionality for network environment management including
    configuration processing, directory management, service coordination,
    event integration, and resource cleanup. Subclasses override abstract
    template methods for environment-specific behavior.

    Template methods to override:
        - `setup_environment()`: Environment-specific setup logic.
        - `teardown_environment()`: Environment-specific cleanup logic.
        - `_setup_network_resolution()`: Configure network address resolution.
        - `_monitor_services()`: Monitor service health and readiness.

    Automatically emits lifecycle events: ``environment_setup_started``,
    ``environment_setup_completed``, ``environment_teardown_started``,
    ``environment_teardown_completed``, ``environment_error_occurred``.
    """

    # The network interface whose packets each service's capture holds
    _capture_interface = "any"

    def __init__(
        self,
        env_config_to_test,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager,
    ):
        """Initialize base network environment with common setup."""
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )
        # Initialize common attributes
        self._initialize_common_attributes()

    def _process_output_directory(self, output_dir: Any) -> None:
        """Process and validate output directory."""
        # Convert Path to string if needed
        if isinstance(output_dir, Path):
            output_dir = str(output_dir)

        self.output_dir = Path(output_dir)

        # Ensure required directories exist
        self._ensure_directories()

    def _ensure_directories(self) -> None:
        """Ensure all required directories exist."""
        os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(os.path.join(self.output_dir, "logs"), exist_ok=True)
        self.logger.debug(f"Ensured directories exist: {self.output_dir}")

    def _initialize_common_attributes(self) -> None:
        """Initialize attributes common to all network environments."""
        self.processes = []
        self.deployed = False
        self.setup_complete = False
        self.teardown_complete = False

        # Timing attributes
        self.setup_start_time = None
        self.setup_end_time = None
        self.deployment_start_time = None
        self.deployment_end_time = None

        # Early termination tracking
        self._early_termination_requested = False
        self._early_termination_reason = None
        self._early_termination_details = None

    def _get_user_mapping_config(self) -> Optional[str]:
        """Get user mapping configuration for containers.

        An id of 0 is an id like any other: it names root.

        Returns:
            Optional[str]: User mapping string in format 'uid:gid' or None for root
        """
        if not hasattr(self, "global_config") or not self.global_config:
            return None

        docker_config = self.global_config.docker
        user_config = docker_config.user_mapping

        if user_config.run_as_host_user:
            try:
                import os

                uid, gid = user_config.custom_uid, user_config.custom_gid
                uid = os.getuid() if uid is None else uid
                gid = os.getgid() if gid is None else gid
                return f"{uid}:{gid}"
            except (AttributeError, OSError):
                if user_config.fallback_to_root:
                    self.logger.warning("Cannot get host user ID, falling back to root")
                    return None
                else:
                    raise RuntimeError(
                        "Cannot determine host user ID and fallback disabled"
                    )
        elif user_config.custom_uid is not None and user_config.custom_gid is not None:
            return f"{user_config.custom_uid}:{user_config.custom_gid}"

        return None

    def _validate_base_config(self) -> None:
        """Validate base configuration requirements."""
        if not self.env_config_to_test:
            self.logger.warning("No environment configuration provided")

        if not self.templates_dir or not os.path.exists(self.templates_dir):
            self.logger.warning(f"Templates directory not found: {self.templates_dir}")

    def setup_environment(
        self,
        services_managers: List[IServiceManager],
        test_config: TestConfig,
        global_config: GlobalConfig,
        timestamp: str,
        plugin_manager: Optional["PluginManager"],
        execution_environment: List["IExecutionEnvironment"],
    ) -> bool:
        """Common setup workflow for network environments.

        This method provides the standard setup sequence while allowing
        subclasses to customize specific steps. An error that ends it is logged
        and sent with the environment's setup failed event, once, before it is
        raised again.

        Args:
            services_managers: The managers of the test's services.
            test_config: The test's configuration.
            global_config: The run's global configuration.
            timestamp: The timestamp that the generated files carry.
            plugin_manager: The manager of the plugins.
            execution_environment: The test's execution environments.

        Returns:
            True when the environment is set up.

        Raises:
            Exception: Whatever a step raises, unchanged.
        """
        self.notify_environment_setup_started(
            details={
                "output_dir": str(self.output_dir),
                "log_dirs": str(self.log_dirs),
                "template_dir": str(self.templates_dir),
                "timestamp": timestamp,
            }
        )

        self.logger.debug(
            f"Initializing {self.env_sub_type} environment with output directory: {self.output_dir}"
            f" and log directories: {self.log_dirs}"
            f" and template directory: {self.templates_dir}"
            f" and timestamp: {timestamp}"
            f" and execution environment: {execution_environment}"
        )
        self.setup_start_time = time.time()
        self.logger.info(f"Setting up {self.env_sub_type} environment")

        try:
            self.update_environment(
                execution_environment,
                global_config,
                plugin_manager,
                services_managers,
                test_config,
            )

            # Process output directory
            self._process_output_directory(self.output_dir)

            # Setup base configuration
            self._validate_base_config()

            # Prepare environment
            self.prepare_environment()

            # Generate services (with execution environment modifications applied)
            self.generate_environment_services(
                paths={
                    "output_dir": str(self.output_dir),
                    "log_dir": str(self.log_dirs),
                    "template_dir": str(self.templates_dir),
                },
                timestamp=timestamp,
            )

            self.setup_end_time = time.time()
            # Notify success
            self.notify_environment_setup_completed(
                success=True,
                details={"duration": self.setup_end_time - self.setup_start_time},
            )

            return True

        except Exception as e:
            self._report_failed_setup(e, execution_environment)

            # Attempt cleanup
            self._safe_cleanup()

            raise

    def _report_failed_setup(
        self, error: Exception, execution_environment: List["IExecutionEnvironment"]
    ) -> None:
        """Log the error that ended the set-up, and send its event.

        An execution environment that failed may have sent that error itself:
        it is not sent again then. An error met here is logged and not raised,
        so that the one that ended the set-up goes on.

        Args:
            error: What ended the set-up.
            execution_environment: The test's execution environments.
        """
        try:
            text = failure_text(error, self.logger)
            self.logger.error(
                f"Environment setup failed for {self.env_sub_type} environment: "
                f"{text}"
            )
            if not setup_failure_was_sent(text, execution_environment):
                self.notify_environment_setup_completed(
                    success=False,
                    details={"error": text, "error_type": type(error).__name__},
                )
        except Exception as e:
            self.logger.error(
                "Could not report the failed environment setup: "
                f"{type(e).__name__}: {e}"
            )

    def teardown_environment(self) -> None:
        """Common teardown workflow for network environments.

        This method provides the standard teardown sequence while allowing
        subclasses to customize specific steps.

        The teardown failed when a step raises, which ends it, and also when it
        goes on after an error that the lifecycle manager kept. Either is sent
        with the environment's teardown failed event and not raised.
        """
        if self.teardown_complete:
            self.logger.debug("Environment already torn down")
            return

        services_stopped = False
        try:
            self.logger.info(f"Tearing down {self.env_sub_type} environment")

            # Notify teardown started
            self.notify_environment_event(
                "environment_teardown_started",
                details={
                    "reason": (
                        "early_termination"
                        if self._early_termination_requested
                        else "test_completed"
                    )
                },
            )

            # Perform environment-specific teardown
            self._teardown_environment()
            kept_error = self._kept_teardown_error()
            services_stopped = kept_error is None

            # Register outputs after services have stopped but before cleanup
            try:
                self.logger.info("Collecting outputs from all services")
                # Collect outputs using the mixin if available
                if hasattr(self, "collect_outputs"):
                    if final_outputs := self.collect_outputs():
                        self.logger.info(
                            f"Successfully collected {len(final_outputs)} output files"
                        )
                    else:
                        self.logger.warning(
                            "No outputs collected despite registration attempts"
                        )
                else:
                    self.logger.warning(
                        "collect_outputs method not available - outputs registered but not collected"
                    )

            except Exception as e:
                self.logger.error(f"Failed to collect outputs during teardown: {e}")

            # Clean up processes
            self._cleanup_processes()

            # Mark teardown complete
            self.teardown_complete = True

            # Notify teardown completed, or the error it went on after
            if kept_error is None:
                self.notify_environment_teardown(success=True)
            else:
                self.notify_environment_teardown(
                    success=False,
                    details={
                        "error": kept_error,
                        "partial_cleanup": services_stopped,
                    },
                )

        except Exception as e:
            self.logger.error(f"Error during teardown: {e}")

            # Notify teardown failure: "error" is the one that ended it, and the
            # event's message also holds one that was kept before it
            errors = [self._kept_teardown_error(), str(e)]
            self.notify_environment_teardown(
                success=False,
                details={
                    "error": str(e),
                    "error_message": "; ".join(filter(None, errors)),
                    "error_type": type(e).__name__,
                    "partial_cleanup": services_stopped,
                },
            )

            # Don't re-raise to allow cleanup to continue

    def _kept_teardown_error(self) -> Optional[str]:
        """Return the error that the lifecycle manager kept from its teardown.

        Returns:
            The error's text; None when it kept none, or for an environment
            that has no lifecycle manager.
        """
        lifecycle_manager = getattr(self, "lifecycle_manager", None)
        kept = getattr(lifecycle_manager, "teardown_error", None)
        return kept if isinstance(kept, str) and kept else None

    @abstractmethod
    def _teardown_environment(self) -> None:
        """Perform environment-specific teardown.

        Subclasses must implement this method for their specific teardown logic.
        """
        raise NotImplementedError()

    @abstractmethod
    def _get_service_log_directory(self, service_name: str) -> Path:
        """Get the log directory for a specific service.

        Args:
            service_name: Name of the service

        Returns:
            Path to the service's log directory
        """
        raise NotImplementedError()

    def _cleanup_processes(self) -> None:
        """Clean up any remaining processes."""
        for proc in self.processes:
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                except Exception as e:
                    self.logger.error(f"Error terminating process: {e}")

        self.processes.clear()

    def _safe_cleanup(self) -> None:
        """Perform safe cleanup in case of errors.

        This method should not raise exceptions.
        """
        try:
            self._cleanup_processes()
        except Exception as e:
            self.logger.error(f"Error during safe cleanup: {e}")

    def run(self) -> bool:
        """Common run implementation.

        Most network environments have similar run logic.
        """
        try:
            if self.deployed:
                self.logger.debug(f"{self.env_sub_type} environment already deployed")
                return True

            self.logger.info(f"Running {self.env_sub_type} environment")

            # Record deployment start time
            self.deployment_start_time = time.time()

            # Launch services
            self.launch_environment_services()

            # Mark as deployed
            self.deployed = True

            self.deployment_end_time = time.time()

            self.logger.info(
                f"{self.env_sub_type} environment deployed successfully in "
                f"{self.deployment_end_time - self.deployment_start_time:.2f} seconds"
            )

            return True

        except Exception as e:
            self.logger.error(f"Failed to run environment: {e}")
            raise

    def prepare(self) -> None:
        """Common prepare implementation.

        Most network environments have similar prepare logic. An error ends the
        preparation and is not logged here: setup_environment logs it, reports
        the failed set-up and raises it. Only a capture that cannot be added to a
        service is logged and passed over.

        Raises:
            OSError: When a log folder cannot be made.
            PantherException: When the post-compile phase that a service's waits
                are added to has a shape that the command processor refuses.
            Exception: What a service manager raises when its commands, volumes
                or role are read.
        """
        self.logger.info(f"Preparing {self.env_sub_type} environment")

        # Ensure directories exist
        self._ensure_directories()

        # Create log directories for services
        for service in self.services_managers:
            self.create_log_dir(service)

        # Add packet capture commands to services
        self._add_packet_capture_commands()
        self.__add_wait_for_testers()
        self.__add_volumes_to_services()
        self.logger.info("Environment prepared successfully")

    def __add_volumes_to_services(self) -> None:
        """Add shared volumes to all services.

        This method injects shared volumes into each service's configuration
        to ensure they can access common resources.
        """
        if not hasattr(self, "services_managers") or not self.services_managers:
            self.logger.debug("No services managers available for volume injection")
            return
        self.logger.info("Adding shared volumes to services")
        for service in self.services_managers:
            # Ensure volumes list exists
            if not hasattr(service, "volumes"):
                service.volumes = []

            self.logger.debug(f"Added shared volumes to {service.service_name}")
        else:
            self.logger.debug(
                f"Skipping volume injection for tester service: {service.service_name}"
            )

    def __add_wait_for_testers(self) -> None:
        """Append each service's coordination waits to its post_compile_cmds.

        In a test where some service is a tester (``is_tester()``), every
        service that is not a tester first waits for the marker an Ivy
        tester's compile step writes (``/app/coordination/*ivy*_ready``), and
        every service that is not a client, a tester included, logs that the
        compilation is complete. In a test without a tester no service gets
        that wait or that log line.

        With or without a tester, every client then waits for the marker of
        the server it targets (``/app/coordination/server_ready_<target>``),
        and every service gets the coordination volume. A client whose target
        is no server of the test waits for any server's marker.

        A wait checks once a second and exits with status 1 when its marker is
        still missing at its limit: ``ivy_compile_wait_seconds`` of the
        environment's configuration for the first wait, 300 for the second.
        """
        if not hasattr(self, "services_managers") or not self.services_managers:
            self.logger.debug(
                "No services managers available for wait command injection"
            )
            return
        self.logger.info("Adding wait commands to services")
        has_tester = any(service.is_tester() for service in self.services_managers)
        ivy_limit = getattr(
            self.env_config_to_test,
            "ivy_compile_wait_seconds",
            NetworkEnvironmentConfig.model_fields["ivy_compile_wait_seconds"].default,
        )
        for service in self.services_managers:
            self.logger.debug(
                f"Processing service: {service.service_name} (client={service.is_client()}, server={service.is_server()}, tester={service.is_tester()})"
            )
            # Ensure coordination volume
            if "coordination:/app/coordination" not in service.volumes:
                service.volumes.append("coordination:/app/coordination")

            # Determine service characteristics
            wait_commands = []

            # In a test with a tester, all non-tester services wait for ivy
            # compilation first
            if has_tester and not service.is_tester():
                self.logger.debug(
                    f"Adding ivy compilation wait logic for service: {service.service_name}"
                )
                wait_script = (
                    'echo "Non-tester service '
                    + service.service_name
                    + ' waiting for ivy compilation..." >> /app/logs/coordination.log\n'
                    "WAIT_COUNT=0\n"
                    f"while [ $WAIT_COUNT -lt {ivy_limit} ]; do\n"
                    "\tif ls /app/coordination/*ivy*_ready 1>/dev/null 2>&1; then\n"
                    '\t\techo "Ivy compilation complete for '
                    + service.service_name
                    + '" >> /app/logs/coordination.log\n'
                    "\t\tbreak\n"
                    "\tfi\n"
                    "\tsleep 1\n"
                    "\tWAIT_COUNT=$((WAIT_COUNT + 1))\n"
                    "done\n"
                    f"if [ $WAIT_COUNT -ge {ivy_limit} ]; then\n"
                    '\techo "ERROR: Timeout waiting for ivy compilation for '
                    + service.service_name
                    + '" >> /app/logs/coordination.log\n'
                    "\texit 1\n"
                    "fi"
                )
                wait_commands.append(wait_script)

            # With or without a tester, a client waits for a server
            if service.is_client():
                self.logger.debug(
                    f"Adding client wait logic for service: {service.service_name}"
                )
                # Client services wait for server readiness
                marker = self._server_marker_awaited_by(service)
                wait_script = (
                    '\necho "Client '
                    + service.service_name
                    + ' now waiting for server services..." >> /app/logs/coordination.log\n'
                    "WAIT_COUNT=0\n"
                    "while [ $WAIT_COUNT -lt 300 ]; do\n"
                    # Server readiness markers are written as
                    # `server_ready_<service>`: the READY_FILE of a server in
                    # entrypoint.sh.jinja, whose own cleanup of stale files
                    # removes `server_ready_*`.
                    # The previous glob here was `*server*_ready`, which requires
                    # a `_ready` SUFFIX and therefore never matched
                    # `server_ready_iut` -- every client waited the full 300 s
                    # and the run died on the service timeout instead.
                    f"\tif ls {marker} 1>/dev/null 2>&1; then\n"
                    '\t\techo "Server services ready - client '
                    + service.service_name
                    + ' can proceed" >> /app/logs/coordination.log\n'
                    "\t\tbreak\n"
                    "\tfi\n"
                    "\tsleep 1\n"
                    "\tWAIT_COUNT=$((WAIT_COUNT + 1))\n"
                    "done\n"
                    "if [ $WAIT_COUNT -ge 300 ]; then\n"
                    '\techo "ERROR: Timeout waiting for server services for client '
                    + service.service_name
                    + '" >> /app/logs/coordination.log\n'
                    "\texit 1\n"
                    "fi"
                )
                wait_commands.append(wait_script)
            else:
                self.logger.debug(
                    f"No additional wait logic needed for service: {service.service_name}"
                )
                # In a test with a tester, the others log that the compilation is done
                if has_tester:
                    wait_commands.append(
                        'echo "Ivy compilation complete - '
                        + service.service_name
                        + ' ready to proceed" >> /app/logs/coordination.log'
                    )

            # Add wait commands to post_compile_cmds if any were defined
            if wait_commands:
                post_compile = service.run_cmd["post_compile_cmds"]
                try:
                    joined = post_compile + wait_commands
                except TypeError:
                    self._refuse_a_misshapen_phase(
                        service, "post_compile_cmds", post_compile
                    )
                    raise
                service.run_cmd["post_compile_cmds"] = joined
                self.logger.debug(
                    f"Added coordination wait commands to {service.service_name} (client={service.is_client()}, server={service.is_server()}, tester={service.is_tester()})"
                )
            else:
                self.logger.debug(
                    f"No coordination wait needed for {service.service_name}"
                )

    def _server_marker_awaited_by(self, client: IServiceManager) -> str:
        """Return the readiness marker that a client waits for, as a shell word.

        Args:
            client: The client's service manager.

        Returns:
            The path of its target's marker. When its target is no server of
            this test, which writes no such marker, the pattern of every
            server's.
        """
        markers = "/app/coordination/server_ready_"
        config = getattr(client, "service_config_to_test", None)
        target = getattr(getattr(config, "protocol", None), "target", None)
        servers = [s.service_name for s in self.services_managers if s.is_server()]
        return markers + (shlex.quote(target) if target in servers else "*")

    @staticmethod
    def _refuse_a_misshapen_phase(
        service: IServiceManager, phase: str, commands: Any
    ) -> None:
        """Let the command processor name a phase that a list could not be added to.

        A shape that the processor accepts passes: the caller raises its own
        error then.

        Args:
            service: The service whose phase it is.
            phase: The phase's key in the service's commands.
            commands: What the service holds there.

        Raises:
            PantherException: When the processor refuses the phase's shape. The
                message names the service and the phase.
        """
        try:
            CommandProcessor().process_commands({phase: commands})
        except PantherException as error:
            raise PantherException(
                message=f"Service '{service.service_name}': {error}",
                severity=error.severity,
                category=error.category,
                context={**error.context, "service_name": service.service_name},
            ) from error

    def _add_packet_capture_commands(self) -> None:
        """Add packet capture commands to all services.

        This method injects tshark commands into each service's pre_run_cmds
        to enable packet capture for network analysis. The capture is the file
        that the service's output patterns call "pcap", which PANTHER collects, or
        <service>.pcap in its log folder; tshark's errors go to packet_capture.log.
        """
        if not hasattr(self, "services_managers") or not self.services_managers:
            self.logger.debug(
                "No services managers available for packet capture injection"
            )
            return

        self.logger.info("Adding packet capture commands to services")
        # What the collection of the outputs looks at
        self._captures = {}

        for service in self.services_managers:
            try:
                service_name = getattr(
                    service, "service_name", service.__class__.__name__
                )

                # Get service timeout or use default
                timeout = getattr(
                    service, "timeout", getattr(service, "service_timeout", 60)
                )
                if hasattr(service, "service_config_to_test") and hasattr(
                    service.service_config_to_test, "timeout"
                ):
                    timeout = service.service_config_to_test.timeout

                pcap_file = f"/app/logs/{service_name}.pcap"
                if hasattr(service, "get_output_file_paths"):
                    paths = service.get_output_file_paths()
                    pcap_file = paths.get("pcap", pcap_file)
                self._captures[service_name] = pcap_file
                pcap_file = shlex.quote(pcap_file)
                # Create the pcap file first
                touch_cmd = f"touch {pcap_file};"
                # Run tshark in background for packet capture
                tshark_cmd = (
                    f"(tshark -a duration:{timeout} "
                    f"-i {self._capture_interface} -w {pcap_file} "
                    "2>> /app/logs/packet_capture.log &);"
                )
                # Add to pre_run_cmds using the mixin method if available
                service.run_cmd["pre_run_cmds"] = service.run_cmd["pre_run_cmds"] + [
                    f"echo 'Starting packet capture for {service_name}...' >> /app/logs/packet_capture.log;",
                    touch_cmd,
                    tshark_cmd,
                    f"echo 'Packet capture command added for {service_name}' >> /app/logs/packet_capture.log;",
                ]

            except Exception as e:
                service_name = getattr(service, "service_name", "unknown")
                self.logger.error(
                    f"Failed to add packet capture for service {service_name}: {e}"
                )

    def _ip_to_decimal(self, ip: str) -> str:
        """Convert IP address to decimal format.

        Args:
            ip: IP address in dotted notation (e.g., "192.168.1.1")

        Returns:
            IP address as decimal string
        """
        try:
            parts = ip.split(".")
            if len(parts) != 4:
                raise ValueError(f"Invalid IP format: {ip}")
            decimal = 0
            for i, part in enumerate(parts):
                decimal += int(part) << (24 - (i * 8))
            return str(decimal)
        except Exception as e:
            self.logger.error(f"Failed to convert IP to decimal: {ip} - {e}")
            return "0"

    def _get_service_port(self, service: IServiceManager) -> int:
        """Extract port from service configuration.

        Args:
            service: Service manager instance

        Returns:
            Port number
        """
        try:
            # Try to get port from service config
            if hasattr(service, "service_config_to_test"):
                config = service.service_config_to_test
                if hasattr(config, "network") and hasattr(config.network, "port"):
                    return config.network.port
                if hasattr(config, "port"):
                    return config.port

            # Default port based on protocol
            if hasattr(service, "service_protocol"):
                protocol_name = service.service_protocol.name.lower()
                if "quic" in protocol_name:
                    return 4443
                elif "http" in protocol_name:
                    return 80

            # Fallback
            return 4443
        except Exception as e:
            self.logger.error(
                f"Failed to get port for service {service.service_name}: {e}"
            )
            return 4443

    @abstractmethod
    def _get_service_ip(self, service_name: str) -> str:
        """Get IP address for a service.

        This method must be implemented by each network environment to provide
        the appropriate IP resolution mechanism.

        Args:
            service_name: Name of the service

        Returns:
            IP address as string
        """
        raise NotImplementedError("Subclasses must implement IP resolution")

    def should_terminate_early(self) -> bool:
        """Check if experiment should terminate early due to environment issues."""
        return self._early_termination_requested

    def request_early_termination(self, reason: str, details: dict = None):
        """Request early experiment termination."""
        self._early_termination_requested = True
        self._early_termination_reason = reason
        self._early_termination_details = details or {}
        self.logger.info(f"Early termination requested: {reason}")

        # Also emit the event through the proper channel
        if hasattr(self, "notify_experiment_early_finish"):
            self.notify_experiment_early_finish(reason, details)

    @abstractmethod
    def _get_service_log_directory(self, service_name: str) -> Path:
        """Get the log directory for a specific service.

        This method must be implemented by each environment to provide
        the correct path mapping for service log directories.

        Args:
            service_name: Name of the service

        Returns:
            Path to the service's log directory
        """
        raise NotImplementedError(
            "Subclasses must implement service log directory resolution"
        )

    def _do_deploy_services(self):
        raise NotImplementedError

    def _do_teardown_environment(self):
        raise NotImplementedError

    def initialize(self, test_config, output_dir, event_manager, global_config):
        """Initialize the network environment."""
        raise NotImplementedError

    def generate_environment_services(self, paths, timestamp):
        """Generate environment service configurations."""
        raise NotImplementedError

    def prepare_environment(self):
        """Prepare the network environment for deployment."""
        raise NotImplementedError

    def launch_environment_services(self):
        """Launch all environment services."""
        raise NotImplementedError

    def deploy_services(self):
        """Deploy services into the environment."""
        raise NotImplementedError
