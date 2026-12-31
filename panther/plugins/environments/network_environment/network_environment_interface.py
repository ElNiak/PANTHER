"""Network environment interface for service orchestration."""

import logging
import os
from abc import abstractmethod
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    from panther.plugins.plugin_manager import PluginManager

from jinja2 import Environment, FileSystemLoader, select_autoescape

from panther.config.core.models.environment import EnvironmentConfig
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.network_resolution import NetworkResolutionContext
from panther.core.command_processor import masked_command_text, masked_commands
from panther.core.exceptions.fast_fail import ConfigurationException
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils import log_omega_config_summary
from panther.plugins.environments.environment_interface import IEnvironmentPlugin
from panther.plugins.environments.execution_environment.execution_environment_interface import (
    IExecutionEnvironment,
)
from panther.plugins.environments.network_environment.tester_build_sources import (
    tester_build_sources,
)
from panther.plugins.services.services_interface import IServiceManager

# PluginManager functionality now integrated into PluginManager


def _shown_parameters(parameters: Any) -> str:
    """Return the text a log line shows for a template's parameters, masked.

    The names in the mapping are the ones the templates read, such as
    ``compose_service_keys``. The mask would take that one for the name of a key
    and hide its value, so it is given the values alone.

    Args:
        parameters: The parameters by name, or one value such as a service's
            manager

    Returns:
        The text, which is ``str(parameters)`` when no value holds a secret
    """
    if not isinstance(parameters, dict):
        return masked_command_text(parameters)
    values = masked_commands(dict(enumerate(parameters.values()))).values()
    return str(dict(zip(parameters, values)))


class INetworkEnvironment(IEnvironmentPlugin):
    """Interface for network-isolated service orchestration environments.

    Extends `IEnvironmentPlugin` to manage multiple services within controlled
    network topologies. Supports Docker Compose, Shadow NS simulation, and
    localhost container environments.

    Lifecycle:
        1. Generate service configurations from templates
        2. Prepare network topology and resources
        3. Launch services in dependency order
        4. Deploy service-specific commands
        5. Integrate execution environments for analysis
        6. Teardown with resource cleanup and output collection

    Uses Jinja2 templates for dynamic configuration generation with
    autoescape, controlled template access, and filter extensions.

    Attributes:
        docker_name: Docker container identifier.
        network_name: Network namespace or Docker network name.
        execution_environment: Integrated execution analysis tools.
        services: Runtime service configuration and state.
        deployment_commands: Service-specific deployment command sequences.
        timeout: Default timeout for service operations.
        global_config: Framework-wide configuration settings.
        test_config: Current test case configuration.
        services_managers: Coordinated service management instances.
        jinja_env: Jinja2 template engine.
        plugin_setup: Flag tracking execution plugin initialization.
        teardown_error: The error of the last teardown, None when it met none:
            the one that ended it before its last step, or else the one that a
            lifecycle manager kept.
    """

    teardown_error: Optional[str] = None

    def __init__(
        self,
        env_config_to_test: EnvironmentConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
    ):
        """Initialize INetworkEnvironment."""
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )
        self.docker_name = None
        self.network_name = f"{env_sub_type}_network"
        self.execution_environment = []

        self.services = {}
        self.deployment_commands = {}
        self.timeout = 300

        self.global_config = None
        self.test_config = None
        self.services_managers = None

        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Environment settings: %s in %s",
                masked_command_text(self.env_config_to_test, configuration=True),
                self.templates_dir,
            )
        self.jinja_env = Environment(
            loader=FileSystemLoader(self.templates_dir),
            autoescape=select_autoescape(["html", "xml", "yml", "yaml"]),
            enable_async=False,
            auto_reload=False,
            cache_size=0,  # Disable caching for security
        )
        self.jinja_env.filters["realpath"] = lambda x: os.path.abspath(x)
        self.jinja_env.filters["is_dict"] = lambda x: isinstance(x, dict)
        self.jinja_env.globals["tester_build_sources"] = tester_build_sources

        # Add regex_replace filter for Docker image name sanitization
        import re

        self.jinja_env.filters["regex_replace"] = (
            lambda value, pattern, replacement: re.sub(pattern, replacement, str(value))
        )
        self.jinja_env.trim_blocks = True
        self.jinja_env.lstrip_blocks = True

        self.plugin_setup = False

    def setup_execution_plugins(
        self,
        timestamp: str,
        services: Optional[List[IServiceManager]] = None,
    ) -> None:
        """Set up every declared execution environment on the given services.

        This is a network environment's one execution-environment setup: each
        execution environment (strace, Valgrind, gdb...) wraps the services'
        commands with the current test context. A failed setup is not caught:
        the execution environment's own exception propagates unchanged, so the
        test fails with it. The experiment manager counts the test as failed
        and consults the fast-fail handler only for its critical types
        (DockerComposeException, PortConflictException,
        IvyCompilationException, ResourceExhaustionException,
        CertificateException).

        Args:
            timestamp: Unique timestamp for this test execution session, used
                for output file naming.
            services: The service managers to set up; defaults to all of
                ``services_managers`` (none when it is unset).

        Raises:
            Exception: Whatever an execution environment's
                ``setup_environment`` raises, unchanged.
        """
        targets = (self.services_managers or []) if services is None else services
        target_names = [service.service_name for service in targets]
        for execution_env in self.execution_environment:
            # INFO, so the last line before a failed setup names the environment.
            self.logger.info(
                "Setting up execution environment %s for services %s",
                execution_env,
                target_names,
            )
            execution_env.setup_environment(
                services_managers=targets,
                test_config=self.test_config,
                global_config=self.global_config,
                timestamp=timestamp,
                plugin_manager=self.plugin_manager,
            )
            self.logger.debug(
                "Set up execution environment %s for services %s",
                execution_env,
                target_names,
            )

    def refuse_execution_environments(self) -> None:
        """Refuse a test that declares execution environments.

        A network environment whose run cannot apply an execution environment
        calls this before it renders anything or builds its own image (the
        test case's prepare_services has already built the service images),
        so a declared one stops the test with a named error instead of being
        ignored.

        Raises:
            ConfigurationException: The test case created at least one
                execution environment; the message names each one. A declared
                environment that failed to build was already dropped with an
                ERROR or WARNING line and is not counted, so a test whose
                declared environments all failed to build is not refused.
        """
        if not self.execution_environment:
            return
        declared = [
            getattr(execution_env, "env_sub_type", None) or type(execution_env).__name__
            for execution_env in self.execution_environment
        ]
        test_name = getattr(self.test_config, "name", None)
        raise ConfigurationException(
            message=(
                f"Test {test_name!r} declares execution environments "
                f"{', '.join(declared)}, which the {self.env_sub_type} network "
                "environment cannot apply: remove them from the test's "
                "execution_environment, or run it under docker_compose"
            ),
            config_file="",
            field="execution_environment",
            validation_error=(
                f"{self.env_sub_type} applies no execution environment; "
                f"declared: {', '.join(declared)}"
            ),
        )

    def update_environment(
        self,
        execution_environment,
        global_config: "GlobalConfig",
        plugin_manager: "PluginManager",
        services_managers: List[IServiceManager],
        test_config: "TestConfig",
    ):
        """Apply configuration updates to active network environment state.

        This method synchronizes the network environment with updated configuration,
        service definitions, and execution contexts. It ensures the environment
        maintains consistency with the current test execution state.

        Configuration updates include:
        1. Service manager registration for service lifecycle coordination
        2. Test configuration updates affecting service behavior
        3. Execution environment integration for analysis tool coordination
        4. Plugin manager updates for dynamic plugin loading
        5. Global configuration changes affecting framework behavior

        The method also performs debug logging of the updated configuration
        to support troubleshooting and monitoring.

        Args:
            execution_environment: Updated list of execution analysis environments
            global_config (GlobalConfig): Current framework-wide configuration settings
            plugin_manager (PluginManager): Plugin management system for dynamic loading
            services_managers (List[IServiceManager]): Updated service management instances
            test_config (TestConfig): Current test case configuration and service definitions

        Returns:
            None: Updates are applied to instance state
        """
        self.services_managers: List[IServiceManager] = services_managers
        self.test_config = test_config
        self.execution_environment = execution_environment
        self.plugin_manager = plugin_manager
        self.global_config = global_config

        self.logger.debug(
            "Output directory: %s, Log directory: %s", self.output_dir, self.log_dirs
        )
        self.logger.debug("Setup environment with:")
        for service in self.services_managers:
            self.logger.debug("Service: %s", service)
        # Log configuration for debugging using summarizer
        from panther.core.utils import log_omega_config_summary

        log_omega_config_summary(self.logger, "Test Config", self.test_config)
        log_omega_config_summary(self.logger, "Global Config", self.global_config)

    def create_log_dir(self, service: IServiceManager):
        """Ensure structured logging directory exists for service output collection.

        Creates service-specific logging directories within the environment's log
        structure to support organized output collection and analysis. The logging
        hierarchy follows the pattern: logs/{service_name}/ for each service.

        This method ensures:
        1. Service-specific log directories are created as needed
        2. Logging structure supports multiple concurrent services
        3. Directory creation is idempotent (safe to call multiple times)
        4. Log directory creation is tracked for monitoring

        Args:
            service (IServiceManager): Service manager instance containing the
                                     service name for directory creation

        Logs:
            Info: Logs successful log directory creation for monitoring and debugging
        """
        log_dir = os.path.join(self.log_dirs, service.service_name)
        if not os.path.exists(log_dir):
            os.makedirs(log_dir)
            self.logger.info("Created log directory: %s", log_dir)

    def generate_from_template(
        self,
        template_name,
        paths,
        timestamp,
        rendered_out_file,
        out_file,
        additional_param=None,
        structured_commands=None,
        **kwargs,
    ):
        """Generate configuration files from Jinja2 templates with comprehensive variable resolution.

        This method transforms Jinja2 templates into environment-specific configuration files
        (Docker Compose, Shadow config, startup scripts) by resolving variables from test
        configuration, service definitions, and runtime context.

        Template Generation Process:
        1. Load template from environment-specific templates directory
        2. Resolve variables from multiple sources (test config, services, etc.)
        3. Apply security filters for shell and YAML quoting
        4. Render template with full variable context
        5. Write rendered output to both generated and final locations

        Variable Sources:
        - services: Service manager instances with configuration
        - test_config: Test case configuration and parameters
        - additional_param: Custom parameters for specific templates
        - structured_commands: Command generation context for execution environments

        Security Features:
        - Template autoescape for HTML/XML/YAML content
        - Shell command quoting via shlex.quote
        - YAML value quoting for safe serialization
        - Disabled template caching to prevent stale configuration

        Args:
            template_name (str): Jinja2 template filename within templates directory
            paths (Dict[str, str]): Logged at DEBUG; not a template variable
            timestamp (str): Logged at DEBUG; not a template variable
            rendered_out_file (str): Path for rendered template output (debugging)
            out_file (str): Path for final configuration file
            additional_param (Dict, optional): Custom template variables
            structured_commands (Dict, optional): Command generation context for execution tools
            **kwargs: Additional template variables

        Returns:
            None: Configuration files are written to specified paths

        Note:
            ShellCommand objects are automatically converted to strings during rendering.
            No preprocessing of commands should be done before calling this method
            to avoid duplicate command generation in output files.
        """
        # # Register shell and YAML quoting filters
        # self.jinja_env.filters["quote_shell"] = lambda s: shlex.quote(str(s))
        # self.jinja_env.filters["quote_yaml"] = lambda s: yaml.safe_dump(str(s)).strip()

        template = self.jinja_env.get_template(template_name)
        self.logger.debug("Template: %s", template)
        self.logger.debug("Services: %s", self.services_managers)
        # Use summarizer for concise config logging
        log_omega_config_summary(self.logger, "Deployment Info", self.test_config)
        self.logger.debug("Paths: %s", paths)
        self.logger.debug("Timestamp: %s", timestamp)
        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Additional Param: %s", _shown_parameters(additional_param)
            )
        self.logger.debug("Structured Commands:")
        if structured_commands is None:
            self.logger.debug("  None")
        elif self.logger.isEnabledFor(logging.DEBUG):
            for cmd_phase, commands in structured_commands.items():
                self.logger.debug("  %s: %s", cmd_phase, masked_command_text(commands))
        rendered = template.render(
            services=self.services_managers,
            test_config=self.test_config,
            additional_param=additional_param,
            structured_commands=structured_commands,
            log_dir=self.log_dirs,
            output_dir=self.output_dir,
            **kwargs,  # Pass any additional parameters to the template
        )
        # Write the rendered content to <env>.generated.yml
        with open(out_file, "w") as f:
            f.write(rendered)
        with open(rendered_out_file, "w") as f:
            f.write(rendered)

    def _resolve_placeholders_in_command(
        self, command: str, context: NetworkResolutionContext
    ) -> str:
        """Resolve the network placeholders of one command.

        Not abstract: an environment that resolves no placeholder need not
        define it.

        Args:
            command: Command text with potential placeholders.
            context: Network resolution context.

        Returns:
            The command with its placeholders resolved.

        Raises:
            NotImplementedError: The environment does not define it.
        """
        raise NotImplementedError()

    def _resolve_placeholders_in_phases(
        self, commands: Dict[str, Any], context: NetworkResolutionContext
    ) -> Dict[str, Any]:
        """Resolve the network placeholders of a service's commands, by phase.

        The run command is a dict: its arguments, binary, working directory and
        environment values are resolved, and its other fields are kept. Every
        other phase is a list, whose text commands are resolved and whose other
        commands are kept as they are.

        Args:
            commands: The service's commands by phase.
            context: Network resolution context.

        Returns:
            A new dict of the same phases, with their placeholders resolved.
        """
        resolved_commands = {}
        for phase, command_data in commands.items():
            if phase == "run_cmd" and isinstance(command_data, dict):
                # Special handling for run_cmd dict structure
                resolved_commands[phase] = {}
                for key, value in command_data.items():
                    if key == "command_args" and isinstance(value, str):
                        # Resolve placeholders in command args
                        resolved_commands[phase][key] = (
                            self._resolve_placeholders_in_command(value, context)
                        )
                    elif key == "command_binary" and isinstance(value, str):
                        # Also resolve placeholders in command binary if present
                        resolved_commands[phase][key] = (
                            self._resolve_placeholders_in_command(value, context)
                        )
                    elif key == "working_dir" and isinstance(value, str):
                        # Resolve placeholders in working directory
                        resolved_commands[phase][key] = (
                            self._resolve_placeholders_in_command(value, context)
                        )
                    elif key == "environment" and isinstance(value, dict):
                        # Resolve placeholders in environment variables
                        resolved_env = {}
                        for env_key, env_value in value.items():
                            if isinstance(env_value, str):
                                resolved_env[env_key] = (
                                    self._resolve_placeholders_in_command(
                                        env_value, context
                                    )
                                )
                            else:
                                resolved_env[env_key] = env_value
                        resolved_commands[phase][key] = resolved_env
                    else:
                        # Keep other fields as-is
                        resolved_commands[phase][key] = value
            else:
                # Normal list processing for other phases
                resolved_commands[phase] = []
                if isinstance(command_data, list):
                    for command in command_data:
                        if isinstance(command, str):
                            resolved_command = self._resolve_placeholders_in_command(
                                command, context
                            )
                            resolved_commands[phase].append(resolved_command)
                        else:
                            # Non-string commands pass through unchanged
                            resolved_commands[phase].append(command)
                else:
                    # If it's not a list, log warning and keep as-is
                    self.logger.warning(
                        f"Unexpected command data type for phase {phase}: {type(command_data)}"
                    )
                    resolved_commands[phase] = command_data

        return resolved_commands

    def resolve_environment_variables(
        self, env_vars: Dict[str, str], known: Optional[Dict[str, str]] = None
    ) -> Dict[str, str]:
        """Resolve environment variables with incremental substitution.

        Processes a dictionary of environment variables, replacing ``${VAR}``
        and ``$VAR`` references with previously resolved values so that
        variables can depend on one another.

        Args:
            env_vars: Dictionary mapping variable names to values that may
                contain ``${VAR}`` or ``$VAR`` references to other variables
                in the same dictionary.
            known: Variables set before these, already resolved, which the
                values may name too. A variable set again sees its earlier
                value there.

        Returns:
            A new dictionary of the names in ``env_vars``. A reference to a
            variable that is not set before it is left as written, and so is any
            other dollar: a bare name is upper case and ends where a shell ends
            it, and a dollar after a dollar or a backslash starts no name.
        """
        import re

        resolved: Dict[str, str] = dict(known or {})
        for key, value in env_vars.items():
            # Replace ${VAR} and $VAR patterns (bare variable names) in one pass:
            # a dollar in the value put in is not read again
            resolved[key] = re.sub(
                r"(?<![$\\])\$(?:\{([^}]+)\}|([A-Z_][A-Z0-9_]*)(?![A-Za-z0-9_]))",
                lambda m: resolved.get(m.group(1) or m.group(2), m.group(0)),
                value,
            )
        return {key: resolved[key] for key in env_vars}

    def is_network_environment(self):
        """Network environment classification for framework orchestration.

        Returns True to indicate this is a network environment that provides
        service orchestration and network isolation capabilities, as opposed
        to execution environments that wrap individual process execution.

        Returns:
            bool: Always True for network environment implementations
        """
        return True

    @abstractmethod
    def generate_environment_services(self, paths: Dict[str, str], timestamp: str):
        """Generate service configurations from templates and test definition.

        Transform test case service definitions into environment-specific service
        configurations (Docker Compose services, Shadow processes, etc.) using
        template-driven generation with path resolution and timestamp coordination.

        Args:
            paths (Dict[str, str]): Path mappings for container/host resolution
            timestamp (str): Unique timestamp for configuration file naming

        Returns:
            Generated service configurations specific to environment type

        Raises:
            NotImplementedError: Must be implemented by concrete environment classes
        """
        raise NotImplementedError()

    @abstractmethod
    def prepare_environment(self):
        """Prepare network topology and resource allocation for service execution.

        Initialize the network environment infrastructure including:
        1. Network namespace or Docker network creation
        2. Resource allocation and limits configuration
        3. Security and isolation setup
        4. Pre-service infrastructure preparation

        Raises:
            Exception: When the environment could not be prepared, which ends the
                test at its set-up; an answer such as False is read by nobody.
            NotImplementedError: Must be implemented by concrete environment classes
        """
        raise NotImplementedError()

    @abstractmethod
    def launch_environment_services(self):
        """Launch services in dependency order with health monitoring.

        Orchestrate service startup ensuring:
        1. Service dependency resolution and ordering
        2. Health checks and readiness verification
        3. Network connectivity validation
        4. Failure detection and recovery strategies

        Raises:
            NotImplementedError: Must be implemented by concrete environment classes
        """
        raise NotImplementedError()

    @abstractmethod
    def run(self):
        """Execute main environment operation loop with service coordination.

        Implement the primary execution loop for environment operation including:
        1. Service monitoring and health checking
        2. Event processing and state updates
        3. Failure detection and recovery
        4. Graceful shutdown coordination

        Raises:
            NotImplementedError: Must be implemented by concrete environment classes
        """
        raise NotImplementedError()

    @abstractmethod
    def deploy_services(self):
        """Execute service-specific deployment commands and initialization.

        Perform post-launch service deployment including:
        1. Service-specific configuration application
        2. Deployment command execution
        3. Service initialization and setup
        4. Deployment verification and validation

        Raises:
            NotImplementedError: Must be implemented by concrete environment classes
        """
        raise NotImplementedError()

    @abstractmethod
    def setup_environment(
        self,
        services_managers: List[IServiceManager],
        test_config: TestConfig,
        global_config: GlobalConfig,
        timestamp: str,
        plugin_manager: "Optional[PluginManager]",
        execution_environment: List[IExecutionEnvironment],
    ):
        """Orchestrate complete network environment setup with service coordination.

        Coordinate the full network environment initialization including:
        1. Service configuration generation and validation
        2. Network topology setup and isolation
        3. Service deployment and health verification
        4. Execution environment integration and coordination

        Args:
            services_managers (List[IServiceManager]): Service management instances
            test_config (TestConfig): Test case configuration and service definitions
            global_config (GlobalConfig): Framework-wide configuration settings
            timestamp (str): Unique timestamp for session coordination
            plugin_manager (Optional[PluginManager]): Plugin management for dynamic loading
            execution_environment (List[IExecutionEnvironment]): Analysis tool integration

        Raises:
            NotImplementedError: Must be implemented by concrete environment classes
        """
        raise NotImplementedError()

    def notify_environment_teardown(
        self, success: bool, details: Optional[Dict[str, Any]] = None
    ) -> None:
        """Send the teardown's event, and keep a failed teardown's error.

        ``teardown_environment`` reports its error here and does not raise it,
        so ``teardown_error`` is where a caller finds it.

        Args:
            success: Whether the teardown reached its last step without an error.
            details: Details of the teardown; ``error`` is a failed one's error.
        """
        self.teardown_error = (
            None
            if success
            else (details or {}).get("error") or "Environment teardown failed"
        )
        super().notify_environment_teardown(success, details)

    @abstractmethod
    def teardown_environment(self):
        """Orchestrate complete network environment cleanup with resource deallocation.

        Coordinate orderly environment shutdown including:
        1. Service termination and graceful shutdown
        2. Network resource cleanup and deallocation
        3. Output collection and finalization
        4. Execution environment cleanup and analysis
        5. Event emission for lifecycle tracking

        Raises:
            NotImplementedError: Must be implemented by concrete environment classes
        """
        raise NotImplementedError()
