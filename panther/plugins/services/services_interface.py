"""The service manager interface that every PANTHER service plugin implements."""

import logging
import os
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

from panther.config.core.models import ProtocolConfig
from panther.config.core.utils.sensitive_keys import (
    is_sensitive_key,
    mask_addresses,
    secret_bearing_names,
)
from panther.core.command_processor import ShellCommand, masked_command_text
from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils import CommandEventMixin

# PluginManager functionality now integrated into PluginManager
from panther.plugins.plugin_interface import IPlugin
from panther.plugins.services.command_templates import (
    command_template_folder,
    protocol_folder_name,
)

# Use TYPE_CHECKING to avoid circular imports
if TYPE_CHECKING:
    from panther.plugins.plugin_manager import PluginManager

# The environment keys PANTHER computes for a service, which win over the
# service's YAML environment on an IUT
_COMPUTED_ENVIRONMENT_KEYS = (
    "ROLE",
    "IS_CLIENT",
    "PROOTPATH",
    "ROOTPATH",
    "MODEL_TYPE",
)


def quote_shell(s: str) -> str:
    """Quote string for safe shell command execution.

    Uses shlex.quote to properly escape special characters in shell arguments,
    preventing command injection vulnerabilities.

    Args:
        s: String to quote for shell safety.

    Returns:
        Shell-safe quoted string.

    Example:
        >>> quote_shell("file with spaces.txt")
        "'file with spaces.txt'"
        >>> quote_shell("normal_file.txt")
        "normal_file.txt"
    """
    return shlex.quote(str(s))


def quote_yaml(s: str) -> str:
    """Quote string for safe YAML document inclusion.

    Uses yaml.safe_dump to properly escape YAML special characters and
    ensure the string can be safely included in YAML documents.

    Args:
        s: String to quote for YAML safety.

    Returns:
        YAML-safe quoted string.

    Example:
        >>> quote_yaml("key: value")
        "'key: value'"
        >>> quote_yaml("simple_string")
        "simple_string"
    """
    return yaml.safe_dump(str(s)).strip()


class IServiceManager(IPlugin, CommandEventMixin):
    """Service manager interface for PANTHER network protocol testing framework.

    Manages service lifecycle, command generation, and configuration for network
    protocol implementations and testing services. Supports both Implementation
    Under Test (IUT) and Tester service types with event-driven architecture.

    Attributes:
        available_types (list): List of valid service types.
        service_type (str): Type of the service (e.g., "testers", "iut").
        templates_dir (str): Directory path for service templates.
        config_versions_dir (str): Directory path for service configuration versions.
        plugin_manager (Optional[PluginManager]): Manager for the plugin.
        service_config_to_test ('ServiceConfig'): Configuration for the service to be tested.
        jinja_env (Environment): Jinja2 environment for template rendering.
        implementation_name (str): Name of the service implementation.
        service_name (str): Name of the service.
        service_protocol (ProtocolConfig): Protocol configuration for the service.
        service_targets (str): Targets for the service.
        service_version (str): Version of the service.
        working_dir (Optional[str]): Working directory for the service.
        process (Optional[subprocess.Popen]): Process for the service.
        available_roles (list): List of available roles for the service.
        volumes (list): List of volumes for the service.
        role (str): Role of the service.
        environments (dict): Environment variables for the service.
        run_cmd (dict): Dictionary containing commands for various stages of service execution.
        container_status (Optional[str]): The container's State.Status as last
            read at teardown, or None when it was not read.
        container_exit_code (Optional[int]): The container's State.ExitCode as
            last read at teardown, kept only for an exited or dead container.
        container_restart_count (Optional[int]): How many times Docker restarted
            the container, as last read at teardown, or None when it was not read.
        container_last_exit_code (Optional[int]): The code of the container's
            last exit as last read at teardown, kept for a container between two
            restarts too, or None while the container is up or has not started.

    Methods:
        render_commands(params, template_name): Renders a command using a Jinja2 template with the provided parameters.
        generate_pre_compile_commands(): Generates pre-compile commands.
        generate_compile_commands(): Generates compile commands.
        generate_post_compile_commands(): Generates post-compile commands.
        generate_pre_run_commands(): Generates pre-run commands.
        generate_run_command(): Generates the run command.
        generate_post_run_commands(): Generates post-run commands.
        get_implementation_name() -> str: Returns the name of the service implementation.
        is_tester() -> bool: Returns True if the service type is "testers".
        handle_event(event): Abstract; handles a dispatched event.
        prepare(plugin_manager): Not defined here; managers that inherit
            ServiceManagerDockerMixin get it from that mixin.
        initialize_commands(): Not defined here; managers that inherit
            ServiceManagerMixin get it from that mixin.
        get_output_patterns() -> List[Tuple[str, str]]: Returns service-specific output patterns.
        record_container_state(status, exit_code, restart_count): Keeps the
            container state read at teardown.
        container_stop_details() -> Dict[str, Any]: Returns the exit code and
            reason the stopped event reports for that state.
    """

    # Class-level, so managers built without __init__ read "not read" too
    container_status: Optional[str] = None
    container_exit_code: Optional[int] = None
    container_restart_count: Optional[int] = None
    container_last_exit_code: Optional[int] = None

    def __init__(
        self,
        service_config_to_test: Any,  # Type annotation as Any to avoid circular imports
        service_type: str,
        protocol: ProtocolConfig,
        implementation_name: str,
        event_manager: Optional[EventManager] = None,
        emitter_registry: Optional[Any] = None,
        global_config: Optional[Any] = None,
        test_case: Optional[
            Any
        ] = None,  # Reference to parent test case for execution environment access
    ):
        """Initialize the service manager from its service configuration.

        Args:
            service_config_to_test: The service's configuration in the test.
            service_type: The service type ("iut" or "testers"), a string or
                an enum member.
            protocol: The protocol configuration the service runs.
            implementation_name: The name of the service implementation.
            event_manager: The event manager the service's events go to.
            emitter_registry: The emitter registry, if the caller has one.
            global_config: The experiment's global configuration.
            test_case: The test case the service belongs to.
        """
        super().__init__()
        CommandEventMixin.__init__(self)  # Initialize the CommandEventMixin

        self.available_types = ["TESTERS", "IUT", "testers", "iut"]
        # Normalize service_type to string
        self.service_type = (
            service_type if isinstance(service_type, str) else service_type.name
        )

        self.service_type_normalized = self.service_type.upper()

        assert self.service_type_normalized in [
            "TESTERS",
            "IUT",
        ], f"Invalid service type: {self.service_type}"

        self._plugin_dir = Path(os.path.dirname(__file__))

        # Always use lowercase in paths for consistency with directory structure
        service_type_path = self.service_type.lower()

        self.templates_dir = command_template_folder(
            service_type_path, protocol.name, implementation_name
        )
        protocol_folder = protocol_folder_name(
            service_type_path, protocol.name, implementation_name
        )
        if self.service_type_normalized == "TESTERS":
            self.config_versions_dir = f"{os.path.dirname(__file__)}/{service_type_path}/{implementation_name}/version_configs/{protocol_folder}/"
        else:
            self.config_versions_dir = f"{os.path.dirname(__file__)}/{service_type_path}/{protocol_folder}/{implementation_name}/version_configs/"

        if not os.path.isdir(self.templates_dir):
            self.logger.error(
                "Templates directory '%s' does not exist.", self.templates_dir
            )
        else:
            templates = os.listdir(self.templates_dir)
            self.logger.debug(
                "Available templates in '%s': %s", self.templates_dir, templates
            )

        self.plugin_manager = None

        # The service master configuration represents the configuration
        # file for the service defined by the plugin itself
        self.service_config_to_test = service_config_to_test

        self.jinja_env = Environment(
            loader=FileSystemLoader(self.templates_dir),
            autoescape=select_autoescape(["html", "xml", "sh"]),
        )
        self.jinja_env.filters["realpath"] = lambda x: os.path.abspath(x)
        self.jinja_env.filters["is_dict"] = lambda x: isinstance(x, dict)
        self.jinja_env.trim_blocks = True
        self.jinja_env.lstrip_blocks = True

        # Initialize event manager and emitter
        self.event_manager = event_manager
        self.emitter_registry = emitter_registry
        self.global_config = global_config
        if event_manager:
            self.event_emitter = ServiceEventEmitter(event_manager)
            self.service_emitter = self.event_emitter  # For CommandEventMixin

        # Service-specific attributes
        # Some attributes are set by the plugin manager, others are set by the plugin itself and the experiment manager
        self.implementation_name = implementation_name
        self.service_name = service_config_to_test.name
        self.service_protocol = protocol
        self.service_targets = (
            ""
            if not self.service_config_to_test.protocol.target
            else self.service_config_to_test.protocol.target
        )
        self.service_version = self.service_config_to_test.protocol.version
        self.working_dir = None
        self.process = None
        self.available_roles = []

        # Store reference to parent test case for execution environment access
        self.test_case = test_case
        self.volumes = []
        self.role = self.service_config_to_test.protocol.role
        self.environments = {}

        # Load environment variables from version_config and the service's YAML
        self._load_version_environment_variables()
        # After any override of the loader, so a tester's own writes count
        self._warn_replaced_config_environment_variables()

        volumes = [
            "shared_logs:/app/sync_logs",
        ]

        self.volumes.extend(volumes)
        self.volumes.extend(self._config_volumes())

        # Default output patterns for this service
        self._output_patterns = self._get_default_output_patterns()
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [],
            "run_cmd": {
                "working_dir": "",
                "command_binary": "",
                "command_args": "",
                "timeout": 60,
                "environment": {},
            },
            "post_run_cmds": [],
        }
        self._plugin_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..")
        )

        # Test context to track which test this service belongs to
        self._test_context = None

        self.build_mode = ""
        self.runtime_mode = "minimal"
        self.z3_source = "local"
        self.docker_image_tag = ""

    def set_test_context(self, test_name: str) -> None:
        """Set the test context for this service manager.

        Args:
            test_name: Name of the test this service belongs to
        """
        self._test_context = test_name
        self.logger.debug(
            "Set test context for service %s: %s", self.service_name, test_name
        )

    def get_test_context(self) -> Optional[str]:
        """Get the test context for this service manager.

        Returns:
            The test name this service belongs to, or None if not set
        """
        return self._test_context

    def render_commands(
        self,
        params: Dict[str, Any],
        template_name: str,
        command_args: Optional[List[str]] = None,
        env_vars: Optional[Dict[str, str]] = None,
        extra_fields: Optional[str] = None,
    ) -> str:
        """Renders a command using a Jinja2 template with the provided parameters.

        The template is one of the service's protocol, from ``templates_dir``. A
        plugin in PANTHER's package that renders its start command here sets
        ``RENDERS_PROTOCOL_TEMPLATES`` to True in its config class: a protocol
        that it has no such folder for is then refused at the load.

        Args:
            params: Dictionary containing regular parameters for template rendering.
            template_name: Name of the template to render.
            command_args: List of command arguments for structured command generation.
            env_vars: Dictionary of environment variables for structured command generation.
            extra_fields: Additional YAML fragments as a string for structured templates.

        Returns:
            str: The rendered command string.
        """
        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Rendering command using template '%s' with parameters: %s",
                template_name,
                masked_command_text(params),
            )

        # Register the quoting filters for shell and YAML
        self.jinja_env.filters["quote_shell"] = quote_shell
        self.jinja_env.filters["quote_yaml"] = quote_yaml

        template = self.jinja_env.get_template(template_name)

        # Enhance the params dict with structured command_args, env_vars and extra_fields if provided
        render_params = dict(params)
        if command_args is not None:
            render_params["command_args"] = command_args
        if env_vars is not None:
            render_params["env_vars"] = env_vars
        if extra_fields is not None:
            render_params["extra_fields"] = extra_fields

        command = template.render(**render_params)

        # Clean up the command string, but preserve newlines for multiline commands
        if "\n" not in command:
            command_str = command.replace("\t", " ").strip()
        else:
            command_str = command

        service_name = self.service_config_to_test.name
        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Generated command for '%s': %s",
                service_name,
                masked_command_text(command_str),
            )
        return command_str

    def _load_version_environment_variables(self):
        """Load environment variables from version_config into self.environments.

        Extracts environment variables from the 'env' section of version_config
        and makes them available for Docker Compose environment generation.
        Also adds dynamic environment variables based on service role and configuration.
        Every service whose ``protocol.role`` is not None gets ROLE (the
        lowercase role) and IS_CLIENT, with or without a version_config; the
        entrypoint writes its ``server_ready_<service>`` marker only when ROLE
        is "server".

        The layers, from earliest to latest (a later one wins): the version
        file's ``env``; the service's YAML ``environment``; ROLE and
        IS_CLIENT; then, only when a version_config is present, PROOTPATH and
        ROOTPATH (the merged SOURCE_DIR, else /opt) and MODEL_TYPE. A version
        file whose ``env`` is not a mapping (null or a list) is read as having
        none, with a WARNING, and the later layers still apply.
        """
        try:
            self.logger.debug(
                "Loading environment variables from version_config for service %s",
                self.service_name,
            )
            # Check if implementation has version_config with environment variables
            impl_config = getattr(self.service_config_to_test, "implementation", None)
            if not impl_config:
                self.logger.debug(
                    f"No implementation config found for service {self.service_name}"
                )
                self._load_config_environment_variables()
                self._load_role_environment_variables()
                return

            version_config = getattr(impl_config, "version_config", None)
            if not version_config or not isinstance(version_config, dict):
                self.logger.debug(
                    f"No version_config found for service {self.service_name}"
                )
                self._load_config_environment_variables()
                self._load_role_environment_variables()
                return

            # Extract environment variables from the 'env' section. An env
            # that is not a mapping (an empty "env:" reads as None) is read as
            # empty, so the YAML merge and the computed keys below still run.
            env_vars = version_config.get("env", {})
            if not isinstance(env_vars, Mapping):
                self.logger.warning(
                    "The version configuration of service %s has an env that is "
                    "not a mapping (%s); PANTHER reads it as empty",
                    self.service_name,
                    "null" if env_vars is None else type(env_vars).__name__,
                )
                env_vars = {}
            if not env_vars:
                self.logger.debug(
                    f"No environment variables in version_config for service {self.service_name}"
                )
                # Don't return here - we still want to add dynamic variables

            # Process environment variables, handling variable substitution.
            # The DEBUG line masks the value of a sensitive name, that of a variable
            # that takes in such a one, and the user part of an address.
            secret_bearing = secret_bearing_names(env_vars.items())
            for env_name, env_value in env_vars.items():
                hidden = is_sensitive_key(env_name) or env_name in secret_bearing
                if isinstance(env_value, str):
                    # Handle $SOURCE_DIR substitution and other common patterns
                    processed_value = env_value.replace("$SOURCE_DIR", "/opt")
                    self.environments[env_name] = processed_value
                    self.logger.debug(
                        "Set environment variable %s=%s for service %s",
                        env_name,
                        "<masked>" if hidden else mask_addresses(processed_value),
                        self.service_name,
                    )
                else:
                    # Handle non-string values by converting to string
                    self.environments[env_name] = str(env_value)
                    self.logger.debug(
                        "Set environment variable %s=%s for service %s",
                        env_name,
                        "<masked>" if hidden else mask_addresses(str(env_value)),
                        self.service_name,
                    )

            # The service's YAML environment beats the version file's env
            self._load_config_environment_variables()

            # Add dynamic environment variables
            # 1. ROLE and IS_CLIENT based on service role
            self._load_role_environment_variables()

            # 2. PROOTPATH and ROOTPATH - these should match the processed SOURCE_DIR
            # If SOURCE_DIR was already set from version config, use its processed value
            # Otherwise, use the default /opt
            source_dir = self.environments.get(
                "SOURCE_DIR", "/opt"
            )  # TODO false -> set by enviornment plugin
            self.environments["PROOTPATH"] = source_dir
            self.environments["ROOTPATH"] = source_dir
            self.logger.debug(
                f"Set PROOTPATH={source_dir} and ROOTPATH={source_dir} for service {self.service_name}"
            )

            if getattr(impl_config, "use_system_models", False):
                # For system models, we might need different paths
                self.environments["MODEL_TYPE"] = "system"
                self.logger.debug(
                    f"Set MODEL_TYPE=system for service {self.service_name}"
                )
            else:
                self.environments["MODEL_TYPE"] = "protocol"
                self.logger.debug(
                    f"Set MODEL_TYPE=protocol for service {self.service_name}"
                )

            self.logger.info(
                f"Loaded {len(self.environments)} environment variables (including dynamic) for service {self.service_name}"
            )

        except Exception as e:
            self.logger.warning(
                f"Failed to load environment variables from version_config for service {self.service_name}: {e}"
            )

    def _load_role_environment_variables(self):
        """Set ROLE and IS_CLIENT in self.environments from ``protocol.role``.

        ROLE is the lowercase role, whether ``protocol.role`` is a
        ``ProtocolRole`` member or a str, and IS_CLIENT is "1" for a client and
        "0" otherwise. The role attribute takes the same lowercase value. A
        service whose ``protocol.role`` is None gets neither variable, and its
        role attribute keeps the None that ``IServiceManager.__init__`` set,
        which the ``role`` property reads as "client".

        The guard for a configuration without ``protocol`` or without
        ``protocol.role`` is never reached from ``IServiceManager.__init__``,
        which reads ``service_config_to_test.protocol.role`` before it calls
        ``_load_version_environment_variables``, the only caller of this
        method. It is reached when this method, or
        ``_load_version_environment_variables``, is called after
        ``service_config_to_test`` was replaced by a configuration without
        ``protocol`` or without ``protocol.role``.
        """
        if not (
            hasattr(self.service_config_to_test, "protocol")
            and hasattr(self.service_config_to_test.protocol, "role")
        ):
            return
        role = self.service_config_to_test.protocol.role
        if role is None:
            return
        # Handle both enum and string values for role
        if hasattr(role, "value"):
            role_str = role.value.lower()
        else:
            role_str = str(role).lower()
        # Set IS_CLIENT: "1" for client role, "0" for server role
        is_client = "1" if role_str == "client" else "0"
        self.environments["ROLE"] = role_str
        self.environments["IS_CLIENT"] = is_client
        self.role = role_str  # Set the role attribute
        self.logger.debug(
            "Set ROLE=%s and IS_CLIENT=%s based on role '%s' for service %s",
            role_str,
            is_client,
            role,
            self.service_name,
        )

    def _config_environment(self) -> Dict[str, str]:
        """Return the service's YAML ``environment`` with str values.

        Returns:
            A new dict, empty when the configuration has no ``environment``
            dict.
        """
        config_env = getattr(self.service_config_to_test, "environment", None)
        if not isinstance(config_env, dict):
            return {}
        return {str(name): str(value) for name, value in config_env.items()}

    def _config_volumes(self) -> List[str]:
        """Return the service's YAML ``volumes`` with absolute host paths.

        A host part that starts with '.', '~' or '/' is made absolute against
        the directory panther runs from, '~' read as the user's home; the
        container path and any ':mode' suffix stay as written. An entry with no
        host part (an anonymous volume) is kept as written.

        Returns:
            A new list, empty when the configuration has no ``volumes`` list.
        """
        config_volumes = getattr(self.service_config_to_test, "volumes", None)
        if not isinstance(config_volumes, list):
            return []
        mounts = []
        for volume in config_volumes:
            host, separator, rest = str(volume).partition(":")
            if separator and host.startswith((".", "~", "/")):
                host = os.path.abspath(os.path.expanduser(host))
            mounts.append(f"{host}{separator}{rest}")
        return mounts

    def _load_config_environment_variables(self) -> None:
        """Copy the service's YAML ``environment`` into ``self.environments``.

        A YAML value replaces the version file's value for the same name.
        Unlike a version file's value, it gets no ``$SOURCE_DIR`` substitution:
        the value kept here holds its ``$`` as written. Under Docker Compose,
        Compose interpolates a ``$`` in the compose file from the docker compose
        command's environment, which PANTHER fills from every service's
        variables. The compose file leaves out a value that leads to a
        variable that names itself, or to a name another service sets
        otherwise. The entrypoint's shell then exports each text as written,
        after those it refers to, expanding it in the container, and that is
        what the process sees.
        Shadow passes it to the process as written. The DEBUG line names the
        keys, never their values.
        """
        config_env = self._config_environment()
        if not config_env:
            return
        self.environments.update(config_env)
        self.logger.debug(
            "Set environment variables %s from the YAML environment of service %s",
            ", ".join(config_env),
            self.service_name,
        )

    def _warn_replaced_config_environment_variables(self) -> None:
        """Log one WARNING naming each YAML key whose value PANTHER replaced.

        Only the keys PANTHER computes (ROLE, IS_CLIENT, PROOTPATH, ROOTPATH
        and MODEL_TYPE) are checked, against the final ``self.environments``.
        A key counts only when ``self.environments`` holds it with a value
        that differs from the YAML one, so a key that a tester's own loader
        writes back from its YAML, a path that is not computed without a
        version_config, or a key the loader never wrote because it failed, is
        not named. The line names keys, never values.
        """
        config_env = self._config_environment()
        replaced = [
            name
            for name in _COMPUTED_ENVIRONMENT_KEYS
            if name in config_env
            and name in self.environments
            and self.environments[name] != config_env[name]
        ]
        if replaced:
            self.logger.warning(
                "Service %s sets %s in its YAML environment; PANTHER replaces "
                "each value with its own",
                self.service_name,
                ", ".join(replaced),
            )

    def generate_pre_compile_commands(self) -> List[Union[str, ShellCommand]]:
        """Generates a list of shell commands to be executed before compilation.

        Returns:
            list: A list of either string commands or ShellCommand objects if available
        """
        # Emit command generation started event
        self.emit_command_generation_started("pre_compile")
        return []

    def generate_compile_commands(self) -> List[Union[str, ShellCommand]]:
        """Generate and return a list of compile commands.

        Returns:
            list: An empty list representing the compile commands.
        """
        # Emit command generation started event
        self.emit_command_generation_started("compile")
        commands = []
        # Only emit if there are actual commands
        if commands:
            self.emit_command_generated("compile", f"{len(commands)} compile commands")
        return commands

    def generate_post_compile_commands(self) -> List[Union[str, ShellCommand]]:
        """Generate a list of post-compile commands.

        This method returns an empty list of strings representing commands
        to be executed after the compilation process.

        Returns:
            List[str]: An empty list of post-compile commands.
        """
        # Emit command generation started event
        self.emit_command_generation_started("post_compile")
        commands = []
        # Only emit if there are actual commands
        if commands:
            self.emit_command_generated(
                "post_compile", f"{len(commands)} post-compile commands"
            )
        return commands

    def generate_pre_run_commands(self) -> List[Union[str, ShellCommand]]:
        """Generates a list of pre-run commands.

        This method returns an empty list of strings, which can be overridden by subclasses
        to provide specific pre-run commands required for their execution context.

        Returns:
            List[str]: An empty list of strings representing pre-run commands.
        """
        # Emit command generation started event
        self.emit_command_generation_started("pre_run")
        commands = []
        # Only emit if there are actual commands
        if commands:
            self.emit_command_generated("pre_run", f"{len(commands)} pre-run commands")
        return commands

    def generate_run_command(self) -> Dict[str, Any]:
        """Generates a dictionary containing the run command configuration.

        Returns:
            dict: A dictionary with the following keys:
            - "working_dir" (str): The working directory for the command.
            - "command_binary" (str): The binary or executable to run.
            - "command_args" (str): The arguments to pass to the command.
            - "timeout" (int): The timeout value for the command execution.
            - "environment" (dict): The environment variables for the command.
        """
        # Emit command generation started event
        self.emit_command_generation_started("run")

        run_cmd = {
            "working_dir": "",
            "command_binary": "",
            "command_args": "",
            "timeout": self.service_config_to_test.timeout,
            "environment": {},
        }

        # Only emit if there's an actual command binary
        command_binary = run_cmd.get("command_binary", "")
        if command_binary:
            cmd_summary = f"Run command: {command_binary}"
            self.emit_command_generated("run", cmd_summary)

        return run_cmd

    def generate_post_run_commands(self) -> List[Union[str, ShellCommand]]:
        """Generates post-run commands."""
        # Emit command generation started event
        self.emit_command_generation_started("post_run")
        commands = []
        # Only emit if there are actual commands
        if commands:
            self.emit_command_generated(
                "post_run", f"{len(commands)} post-run commands"
            )
        return commands

    def get_implementation_name(self) -> str:
        """Return the name of the implementation this manager runs.

        Returns:
            str: The implementation name.
        """
        return self.implementation_name

    def get_supported_features(self) -> Dict[str, bool]:
        """Return the feature flags of the implementation this manager runs.

        Service bases override this with their implementation's flags; a
        manager that declares none reports an empty dict. The deployment
        metadata carries these flags under ``"features"``.

        Returns:
            Dict[str, bool]: Feature name to whether it is supported.
        """
        return {}

    def is_tester(self):
        """Return True if this service is a tester, not an IUT implementation."""
        return self.service_type_normalized == "TESTERS"

    @property
    def role(self) -> str:
        """Get the service role (client/server).

        Returns:
            str: The configured role as it was set, or "client" when no role
            is set.
        """
        role = getattr(self, "_role", None)
        return "client" if role is None else role

    @role.setter
    def role(self, value) -> None:
        """Set the service role."""
        self._role = value

    @property
    def protocol_version(self) -> str:
        """Get the protocol version."""
        return self._protocol_version or "default"

    def is_client(self) -> bool:
        """Check if this service is a client."""
        return self.role.lower() == "client"

    def is_server(self) -> bool:
        """Check if this service is a server."""
        return self.role.lower() == "server"

    def set_event_manager(self, event_manager: EventManager):
        """Set the event manager for this service manager.

        Args:
            event_manager: The event manager to set
        """
        self.event_manager = event_manager
        self.event_emitter = ServiceEventEmitter(event_manager)

    def _do_prepare(self, plugin_manager: "Optional[PluginManager]" = None):
        """Prepare the service with proper event notifications.

        Args:
            plugin_manager: Plugin manager for creating dependencies
        """
        # Logger is provided by LoggerMixin
        self.logger.debug("Preparing service %s", self.service_name)
        self.plugin_manager = plugin_manager

        # Note: event_emitter is already initialized in IServiceManager parent class
        # It uses ServiceEventEmitter which provides typed service events
        if hasattr(self, "event_emitter") and self.event_emitter:
            self.logger.debug("ServiceEventEmitter already initialized")

        try:
            # Get test case name from service_config_to_test if available
            test_case = getattr(
                self.service_config_to_test, "test_case", "unknown_test"
            )

            # Defensive check for event_emitter before emitting events
            if hasattr(self, "event_emitter") and self.event_emitter:
                # Notify preparation started
                self.notify_service_event(
                    "preparation_started",
                    service_id=self.implementation_name,
                    service_name=self.service_name,
                    details={
                        "service_type": self.service_type,
                        "implementation": self.implementation_name,
                        "test_case": test_case,
                    },
                )
                self.logger.debug("Emitted service preparation started event")

            # Note: Preparation logic is handled by ServiceManagerDockerMixin.prepare() via MRO.
            # The _do_prepare() hook is no longer called from this base class.
            result = None

            # Also emit service started event with defensive check
            if hasattr(self, "event_emitter") and self.event_emitter:
                self.notify_service_started(
                    details={
                        "service_name": self.service_name,
                        "implementation": self.implementation_name,
                        "protocol": (
                            self.service_protocol.name
                            if self.service_protocol
                            else "unknown"
                        ),
                        "test_case": test_case,
                    }
                )
                self.logger.debug("Emitted service started event")

            return result

        # Using a general exception handler here is intended to catch all possible errors
        # during service preparation to ensure proper error notification
        except Exception as e:  # pylint: disable=broad-except
            # Get test case name from service_config_to_test if available
            test_case = getattr(
                self.service_config_to_test, "test_case", "unknown_test"
            )

            # Defensive check for event_emitter before emitting events
            if hasattr(self, "event_emitter") and self.event_emitter:
                # Notify general error
                self.notify_service_error(
                    error_type="preparation_failed",
                    error_message=str(e),
                    details={
                        "service_name": self.service_name,
                        "implementation": self.implementation_name,
                        "exception_type": type(e).__name__,
                        "test_case": test_case,
                    },
                )
                self.logger.debug("Emitted service error event")

            # Re-raise the exception
            raise

    def stop(self):
        """Stop the service.

        This default implementation just handles event notification.
        Subclasses should override _do_stop to implement actual stop logic.
        The stopped event carries the container exit code and reason that
        container_stop_details returns; a failed stop keeps its own reason.
        """
        self.logger.debug("Stopping service %s", self.service_name)

        try:
            # Notify stopping
            self.notify_service_event(
                "stopping",
                service_id=self.implementation_name,
                service_name=self.service_name,
                details={
                    "service_type": self.service_type,
                },
            )

            # Actual stop logic should be implemented in _do_stop
            result = self._do_stop()

            # Notify success, with the container's exit code and reason when
            # its state was read
            details = {
                "implementation": self.implementation_name,
                "clean_shutdown": True,
                **self.container_stop_details(),
            }
            self.notify_service_stopped(True, details)

            return result
        # Using a general exception handler to ensure proper error notification
        except Exception as e:  # pylint: disable=broad-except
            # Notify error
            details = {
                "implementation": self.implementation_name,
                "exception_type": type(e).__name__,
            }
            # The stopped event keeps the stop failure as its reason and carries
            # the container's exit code when one was read
            self.notify_service_stopped(
                False,
                {
                    **details,
                    "exit_code": self.container_stop_details().get("exit_code"),
                },
            )
            self.notify_service_error(
                error_type="stop_failed", error_message=str(e), details=details
            )
            raise

    def record_container_state(
        self,
        status: Optional[str],
        exit_code: Optional[int],
        restart_count: Optional[int] = None,
    ) -> None:
        """Keep the container state read for this service at teardown.

        The exit code is kept only for a container that has exited or is dead,
        and only when it is an integer that is not a boolean; a running
        container has no exit code yet. ``container_last_exit_code`` keeps it
        for every container that has started and is not up, one Docker is about
        to restart included. The restart count is kept when it is an integer that
        is not a boolean. Recording ``None`` as the status clears an earlier
        reading.

        Args:
            status: The container's ``State.Status``, or None when nothing was
                read.
            exit_code: The container's ``State.ExitCode``, or None.
            restart_count: The container's ``RestartCount``, or None.
        """
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            exit_code = None
        self.container_status = status
        self.container_exit_code = exit_code if status in ("exited", "dead") else None
        # ExitCode is 0 before the first exit, and Docker resets it at a start
        self.container_last_exit_code = (
            exit_code if status not in (None, "created", "running", "paused") else None
        )
        self.container_restart_count = (
            restart_count
            if status is not None
            and isinstance(restart_count, int)
            and not isinstance(restart_count, bool)
            else None
        )

    def container_stop_details(self) -> Dict[str, Any]:
        """Return the exit code and reason the stopped event reports.

        Returns:
            An empty dict when no container state was read. Otherwise a dict
            with ``exit_code`` (the container's code, or None while it has
            none) and ``reason``: "Container <status> with code <code>" for an
            exited or dead container with an integer code (not a boolean),
            "Container still running at teardown" for a running one, and
            "Container in state <status> at teardown" otherwise.
        """
        status = self.container_status
        if status is None:
            return {}
        exit_code = self.container_exit_code
        if exit_code is not None:
            return {
                "exit_code": exit_code,
                "reason": f"Container {status} with code {exit_code}",
            }
        if status == "running":
            return {"exit_code": None, "reason": "Container still running at teardown"}
        return {
            "exit_code": None,
            "reason": f"Container in state {status} at teardown",
        }

    def _do_stop(self):
        """Perform the actual service stop work.

        To be implemented by subclasses. The default implementation just returns True.

        Returns:
            Implementation-specific result. By default, returns True to indicate success.
        """
        # Default implementation just succeeds
        self.logger.debug(
            "Default _do_stop implementation called for %s", self.service_name
        )
        return True

    def _get_default_output_patterns(self) -> List[Tuple[str, str]]:
        """Get default output patterns based on service type and protocol.

        Returns:
            List of (output_type, filename_pattern) tuples
        """
        # Base patterns common to all services
        base_patterns = [
            ("stdout", "stdout.log"),
            ("stderr", "stderr.log"),
            ("logs", "{service_name}.log"),
        ]

        # Add protocol-specific patterns if available
        if hasattr(self, "service_protocol") and self.service_protocol:
            protocol_name = getattr(self.service_protocol, "name", None)
            if protocol_name:
                base_patterns.extend(
                    self._get_protocol_specific_patterns(protocol_name)
                )

        # Add service type specific patterns
        if self.service_type_normalized == "TESTERS":
            base_patterns.extend(
                [
                    ("test_results", "test_results.json"),
                    ("test_log", "test_{service_name}.log"),
                    ("analysis", "analysis_{service_name}.json"),
                ]
            )

        return base_patterns

    def _get_protocol_specific_patterns(self, protocol: str) -> List[Tuple[str, str]]:
        """Get protocol-specific output patterns.

        Args:
            protocol: Protocol name (e.g., 'quic', 'tcp', 'http')

        Returns:
            List of (output_type, filename_pattern) tuples
        """
        protocol_patterns = {
            "quic": [
                ("qlog", "*.qlog"),
                ("keys", "*keys.log"),
                ("sslkeylog", "sslkeylogfile.txt"),
                ("pcap", "{service_name}.pcap"),
                ("congestion", "*congestion*.log"),
            ],
            "tcp": [
                ("pcap", "{service_name}.pcap"),
                ("tcpdump", "*.pcap"),
                ("netstat", "*netstat*.log"),
            ],
            "http": [
                ("access_log", "access.log"),
                ("error_log", "error.log"),
                ("har", "*.har"),
                ("sslkeylog", "sslkeylogfile.txt"),
            ],
            "http3": [  # HTTP/3 over QUIC
                ("qlog", "*.qlog"),
                ("keys", "*keys.log"),
                ("har", "*.har"),
                ("h3_log", "*h3*.log"),
            ],
        }

        return protocol_patterns.get(protocol.lower(), [])

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get output patterns for this service.

        This method can be overridden by subclasses to provide custom patterns.

        Returns:
            List[Tuple[str, str]]: (output_type, filename_pattern) tuples where:

            - output_type: Category of output (e.g., 'stdout', 'pcap', 'qlog')
            - filename_pattern: Pattern to match files (supports {service_name} placeholder and glob patterns)
        """
        return self._output_patterns

    def get_additional_output_discovery_patterns(self) -> Dict[str, List[str]]:
        """Get additional patterns for discovering outputs not covered by standard patterns.

        Override this in subclasses to provide custom discovery patterns.

        Returns:
            Dict mapping output types to lists of glob patterns
        """
        return {}

    def get_output_file_paths(self, log_base_path: str = "/app/logs") -> Dict[str, str]:
        """Get the actual output file paths that will be used by this service.

        This method converts output patterns into concrete file paths that can be
        used in entrypoint scripts for redirecting output.

        Args:
            log_base_path: Base path where logs will be stored (default: /app/logs)

        Returns:
            Dict mapping output types to concrete file paths
        """
        output_paths = {}
        service_name = self.service_name

        for output_type, pattern in self.get_output_patterns():
            # Skip glob patterns for command generation
            if "*" in pattern:
                continue

            # Replace {service_name} placeholder
            filename = pattern.format(service_name=service_name)

            # Create full path
            full_path = f"{log_base_path}/{filename}"
            output_paths[output_type] = full_path

        return output_paths

    def get_standard_redirections(self) -> Dict[str, str]:
        """Get standard I/O redirections for command execution.

        Returns:
            Dict with 'stdout' and 'stderr' paths, or empty dict if using defaults
        """
        paths = self.get_output_file_paths()
        redirections = {}

        # Check for stdout/stderr in output patterns
        if "stdout" in paths:
            redirections["stdout"] = paths["stdout"]
        if "stderr" in paths:
            redirections["stderr"] = paths["stderr"]

        return redirections
