"""Docker Compose network environment plugin for PANTHER framework - version.

This module provides a Docker Compose-based network environment implementation
that uses the base class and mixins to eliminate code duplication.
"""

import logging
import os
import re
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

import yaml

from panther.config.core.models.environment import EnvironmentConfig
from panther.config.core.models.network_resolution import NetworkResolutionContext
from panther.config.core.utils.sensitive_keys import (
    assigned_values,
    environment_dump_command,
    names_cut_from_secrets,
    secret_bearing_names,
)
from panther.core.command_processor import (
    CommandProcessor,
    masked_command_text,
    masked_commands,
    shown_command,
)
from panther.core.events.base.event_base import BaseEvent
from panther.core.exceptions.fast_fail import (
    PortConflictException,
    ResourceExhaustionException,
)
from panther.core.observer.base.observer_interface import IObserver
from panther.core.observer.impl.command_audit_observer import CommandAuditObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.outputs.output_environment_mixins import StandardOutputCollectorMixin
from panther.core.template.template_renderer import TemplateRenderer
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.environments.network_environment.base_network_environment import (
    BaseNetworkEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.background_service_monitor import (
    BackgroundServiceMonitor,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (
    AuxiliaryNetworkConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_command_adapter import (
    DockerComposeCommandAdapter,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_lifecycle_manager import (
    DockerComposeLifecycleManager,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_output_manager import (
    DockerComposeOutputManager,
    writes_reports_after_its_command,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_port_manager import (
    PANTHER_PROJECT_LABEL,
    DockerComposePortManager,
)
from panther.plugins.environments.network_environment.docker_compose.docker_network_resolver import (
    DockerComposeNetworkResolver,
)
from panther.plugins.environments.network_environment.docker_compose.run_timeout import (  # noqa: E501
    read_run_timeout,
)
from panther.plugins.environments.network_environment.mixins import (
    ErrorHandlerMixin,
    StatusMonitorMixin,
    SubprocessExecutorMixin,
)
from panther.plugins.services.services_interface import IServiceManager

# The environment keys docker-compose.yml.jinja writes for every service, with
# its own values, before the service's environments; the template skips a
# service's value for each of them, so each key is written once, and
# entrypoint.sh.jinja exports no service value for them, so the process keeps
# PANTHER's values (the entrypoint then moves SSLKEYLOGFILE under
# /app/logs/artifacts/).
COMPOSE_FILE_ENVIRONMENT_KEYS = (
    "SSLKEYLOGFILE",
    "ZRTT_SSLKEYLOG_FILE",
    "UID",
    "GID",
    "AUX_NETWORK_SUBNET",
)

# The run's end events: a run that reaches its tests ends with one of them (a
# dry run sends neither, and a run stopped before its tests may send neither).
# Either one stops the environment's background monitor and unsubscribes the
# environment.
# experiment.finished_early is not subscribed to: once environments exist, a
# run that sends it also sends experiment.failed.
RUN_END_EVENT_TYPES = ("experiment.completed", "experiment.failed")

# A name the entrypoint's shell can export.
_SHELL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# How many parentheses or braces deep a $(...) may nest others and still be read
# as closed.
_NESTED_PARENTHESES = 4


def _closed_substitution_pattern() -> str:
    """Return the pattern of a ``$(...)`` that is closed.

    A parenthesis inside quotes or after a backslash closes nothing. Inside
    double quotes a ``$(...)`` and a ``${...}`` are each read whole, with their
    own quoted strings. Each alternative starts with a character of its own, so
    a text matches in one way only.

    The pattern is no shell parser: a lone quote in a comment, an escaped quote
    in ``$'...'``, and any parentheses nested more than four deep inside the
    ``$(...)`` make it read as text, though a closed ``$(...)`` inside it is
    still found. So does a double quote between single quotes in a ``${...}``
    inside double quotes, and such a ``${...}`` counts as one level too. The
    pattern also reads what stands in a comment: a parenthesis there closes the
    ``$(...)`` for it but not for the shell, and a lone backquote there can keep
    the shell from reading the whole script.

    Returns:
        The pattern, for a regular expression whose ``.`` matches a newline.
    """
    word = r"""[^()'"\\]|\\.|'[^']*'"""
    dollar = r"\$(?![({])"
    quoted = rf'"(?:[^"\\$]|\\.|{dollar})*"'
    body = rf"{word}|{quoted}"
    for _ in range(_NESTED_PARENTHESES):
        nested = rf"\((?:{body})*\)"
        braced = rf'\{{(?:[^}}"\\$]|\\.|{dollar}|{quoted})*\}}'
        dollar = rf"\$(?:(?![({{])|{nested}|{braced})"
        quoted = rf'"(?:[^"\\$]|\\.|{dollar})*"'
        body = rf"{word}|{quoted}|{nested}"
    return rf"\$\((?:{body})*\)"


# What a shell reads inside double quotes: what stays for it to expand (a closed
# $(...), or the $ of a $NAME or of a closed ${...} that expands a variable: a #
# or ! at most, the name, then the brace's end or an operator), the $$ that
# stands for one dollar, and each other character it would not take as written.
_READ_IN_DOUBLE_QUOTES = re.compile(
    rf"(?P<kept>{_closed_substitution_pattern()}"
    rf"|\$(?={_SHELL_NAME.pattern}"
    rf"|\{{[#!]?{_SHELL_NAME.pattern}(?:\}}|[-:=?+#%/^,@\[][^}}]*\}})))"
    r"""|\$\$|[\\"`$]""",
    re.DOTALL,
)


def _export_text(value: Any) -> str:
    """Return an environment value as text for a double-quoted shell string.

    The shell then reads the value as written, line breaks and quotes
    included, except for a dollar. ``$NAME``, a closed ``${...}`` that expands
    a variable (``${NAME}``, ``${NAME:-default}``, ``${#NAME}``) and a closed
    ``$(...)`` expand, and ``$$`` is one dollar. A dollar inside the ``$(...)``
    is left for the command it runs, so ``$$`` is not one dollar there. Any
    other ``$`` stays a dollar, such as the one of ``${my.key}``, which would
    end the service's exports, or of an unclosed ``$(``, which would keep the
    whole script from being read. A ``${...}`` that opens like an expansion and
    is none, such as ``${#NAME%x}``, still ends the service's exports.

    A quote, a backslash or a backquote inside a ``${...}`` is text too: the
    default of ``${NAME:-"a b"}`` holds its quotes, as Docker Compose reads it,
    and ``${NAME//"a"/b}`` looks for the quotes as well. A ``${NAME:-`` that only
    a later brace closes, or a lone single quote in a ``${...}``, can keep the
    whole script from being read.

    Args:
        value: The environment value; one that is not text is read as its text.

    Returns:
        The text, with a backslash before each character that needs one.
    """
    return _READ_IN_DOUBLE_QUOTES.sub(
        lambda match: match["kept"] or "\\" + match[0][0], str(value)
    )


def _names_a_shell_cannot_export(
    service: IServiceManager,
    run_environment: Dict[str, Any],
    logger: logging.Logger,
    left_out_by: str,
    of_its_own: str = "",
) -> List[str]:
    """Return a service's environment names no shell can export, warning of each.

    A shell exports a name of ASCII letters, digits and underscores that does
    not start with a digit. Written into a script, any other name fails its
    export line or runs as a command. One WARNING per name says which script
    leaves it out, and names the service and the name, never its value.

    Args:
        service: The service manager whose ``environments`` is read.
        run_environment: The run command's own environment.
        logger: The environment's logger.
        left_out_by: What leaves the names out, as the WARNING says it.
        of_its_own: The end of the WARNING for a name of the service's own
            environment.

    Returns:
        Each such name of either environment, once.
    """
    environments = getattr(service, "environments", None) or {}
    names = [
        name
        for name in dict.fromkeys([*environments, *run_environment])
        if not _SHELL_NAME.fullmatch(str(name))
    ]
    for name in names:
        logger.warning(
            "%s %s sets %r in its environment, which is not a name a shell "
            "can export: %s leaves it out%s",
            ("Service" if name in environments else "The run command of service"),
            service.service_name,
            name,
            left_out_by,
            of_its_own if name in environments else "",
        )
    return names


def _yaml_text(value: Any) -> str:
    """Return an environment name or value as a YAML string on one line.

    Args:
        value: The name or value; one that is not text is read as its text.

    Returns:
        The double-quoted YAML string, which a YAML reader reads back as that text.
    """
    return yaml.dump(
        str(value), default_style='"', allow_unicode=True, width=float("inf")
    ).removesuffix("\n")


def _final_command_text(commands: Any) -> str:
    """Return one phase of a service's processed commands as text.

    Args:
        commands: The phase's processed commands: a list of command dicts (each
            with its ``command``), or the run phase's dict.

    Returns:
        The commands of a list, one per line; the run phase's dict as its
        text; an empty string for an empty phase.
    """
    if not commands:
        return ""
    if isinstance(commands, list):
        return "\n".join(
            command.get("command", "") if isinstance(command, dict) else str(command)
            for command in commands
        )
    return str(commands)


def _variables_as_written(
    service: IServiceManager,
    run_environment: Mapping[str, Any],
    commands: Mapping[str, Any],
) -> List[Tuple[str, Any]]:
    """Return the variables of a service's script, for ``secret_bearing_names``.

    Args:
        service: The service.
        run_environment: The environment of its run command.
        commands: Its commands, by phase.

    Returns:
        The names and values, before a shell reads them: the service's own, those
        of the run command, and those that the lists of commands set.
    """
    phase_text = "\n".join(
        _final_command_text(phase)
        for phase in commands.values()
        if isinstance(phase, list)
    )
    return [
        *(getattr(service, "environments", None) or {}).items(),
        *run_environment.items(),
        *assigned_values(phase_text),
    ]


# The name of a function a command defines, where a command may start
_COMMAND_START = r"(?:^|[;&|(){]|(?<![\w.-])(?:then|do|else)(?=[ \t]))[ \t]*"
_DEFINED_FUNCTION = re.compile(
    rf"{_COMMAND_START}(?:function[ \t]+)?([\w.-]+)[ \t]*\([ \t]*\)"
    rf"|{_COMMAND_START}function[ \t]+([\w.-]+)",
    re.MULTILINE,
)

# What turns the tracing off: set +x with other options or without, set +o
# xtrace, set - and shopt -uo xtrace
_STOPS_TRACING = re.compile(
    r"(?<![\w.-])(?:set[ \t][^\n;&|]*\+(?:[A-Za-z]*x|[A-Za-z]*o[ \t]+xtrace)"
    r"|set[ \t]+-(?=[\s;&|)}]|\Z)|shopt[ \t][^\n;&|]*xtrace)"
)


def _run_command_text(run_command: Dict[str, Any]) -> str:
    """Return the run command as the one line the entrypoint runs."""
    arguments = run_command.get("command_args")
    if isinstance(arguments, (list, tuple)):
        arguments = " ".join(str(argument) for argument in arguments)
    binary = run_command.get("command_binary")
    return f"{binary or ''} {arguments or ''}".replace("\n", " ").strip()


def _names_one_of(functions: Set[str], command: str) -> bool:
    """Tell whether a word of a command is the name of one of some functions."""
    return not functions.isdisjoint(re.findall(r"[\w.-]+", command))


def _functions_with(texts: Iterable[str], holds: Callable[[str], bool]) -> Set[str]:
    """Return the functions whose definition holds something, or calls such a one.

    Args:
        texts: The commands, each of which may define functions.
        holds: Tells whether a command's text holds it.

    Returns:
        The names of the functions, found through any number of calls.
    """
    defining = [
        (text, bool(holds(text)), {a or b for a, b in _DEFINED_FUNCTION.findall(text)})
        for text in texts
    ]
    functions: Set[str] = set()
    found = True
    while found:
        found = False
        for text, holds_it, names in defining:
            if not names <= functions and (holds_it or _names_one_of(functions, text)):
                functions |= names
                found = True
    return functions


def _only_defines_a_function(text: str) -> bool:
    """Tell whether a command is one ``name() { ... }`` with nothing after it."""
    if not re.match(r"\s*(?:function[ \t]|[\w.-]+[ \t]*\([ \t]*\))", text):
        return False
    words = [word for word in re.split(r"[\s;&|()]+", text) if word]
    depth = 0
    for at, word in enumerate(words, 1):
        depth += (word == "{") - (word == "}")
        if word == "}" and depth == 0:
            return at == len(words)
    return False


def _runs_in_the_scripts_shell(command: Any) -> bool:
    """Tell whether the entrypoint runs a processed command in its own shell.

    It does so with an assignment command, a command of several lines, as which a
    function's definition counts, and a critical function call; each other one gets
    a bash of its own.
    """
    metadata = command.get("metadata") if isinstance(command, dict) else None
    metadata = metadata or {}
    return bool(
        metadata.get("is_environment_variable_assignment")
        or metadata.get("is_multiline")
        or (metadata.get("is_critical") and metadata.get("is_function_call"))
    )


def _hidden_commands(
    processed_commands: Dict[str, Any], secret_bearing: Set[str]
) -> Tuple[Dict[str, List[Dict[str, Any]]], Set[str]]:
    """Tell which phase commands the entrypoint's log must not show as they are.

    Args:
        processed_commands: A service's processed commands, by phase.
        secret_bearing: Its variables that take in a secret from another one or
            hold an address with a user name or password.

    Returns:
        For each phase that is a list, one entry per command: ``shown``, the
        text its log lines show in its place, empty when they show the command
        itself; ``untraced``, whether bash must not trace it, which also holds
        for a command that names a function whose definition hides something, or
        a function that calls such a one; and ``stays_off``, whether it may turn
        the script's own tracing off, by a ``set +x`` in its text or in a
        function it names. One in a file that it sources is not seen. Then the
        names of the functions that hide something, for the run command.
    """
    phases = {
        phase: [(command, _final_command_text([command]), {}) for command in commands]
        for phase, commands in processed_commands.items()
        if isinstance(commands, list)
    }
    entries = [entry for commands in phases.values() for entry in commands]
    texts = [text for _, text, _ in entries]
    shown = {text: shown_command(text, secret_bearing) for text in texts}
    functions = _functions_with(texts, shown.get)
    silencing = _functions_with(texts, _STOPS_TRACING.search)
    for command, text, hidden in entries:
        hidden["shown"] = shown[text]
        hidden["untraced"] = bool(shown[text]) or _names_one_of(functions, text)
        hidden["stays_off"] = (
            _runs_in_the_scripts_shell(command)
            and not _only_defines_a_function(text)
            and bool(_STOPS_TRACING.search(text) or _names_one_of(silencing, text))
        )
    return {
        phase: [hidden for _, _, hidden in commands]
        for phase, commands in phases.items()
    }, functions


class DockerComposeState(Enum):
    """State management for Docker Compose deployment phases."""

    INITIALIZING = "initializing"
    STARTING_COMPOSE = "starting_compose"
    COMPOSE_UP = "compose_up"
    MONITORING_SERVICES = "monitoring_services"
    SERVICES_READY = "services_ready"
    FAILED = "failed"


@register_plugin(
    plugin_type=PluginType.NETWORK_ENVIRONMENT,
    name="docker_compose",
    version="2.0.0",
    description="Docker Compose network environment with reduced duplication",
    author="PANTHER Team",
    capabilities=["container_orchestration", "network_isolation", "service_discovery"],
    external_dependencies=["docker", "docker-compose>=2.0"],
)
class DockerComposeEnvironment(
    BaseNetworkEnvironment,
    SubprocessExecutorMixin,
    StatusMonitorMixin,
    ErrorHandlerMixin,
    StandardOutputCollectorMixin,
    IObserver,
):
    """Docker Compose network environment for container-based protocol testing.

    Orchestrates multi-service Docker Compose deployments with network isolation,
    template-driven configuration (Jinja2), background health monitoring, and
    execution environment integration (strace, Valgrind, etc.).

    Lifecycle: Docker setup -> network creation -> docker-compose.yml generation ->
    container startup -> deployment & analysis -> monitoring -> teardown.

    Combines ``BaseNetworkEnvironment`` for service coordination,
    ``SubprocessExecutorMixin`` for Docker CLI, ``StatusMonitorMixin`` for health
    checks, ``ErrorHandlerMixin`` for recovery, ``StandardOutputCollectorMixin``
    for output collection, and ``IObserver`` for event-driven monitoring.

    Attributes:
        name: Environment instance identifier.
        env_name: Environment name for template variable resolution.
        template_renderer: Jinja2 template processing engine.
        network_resolver: Docker network placeholder resolution.
        port_manager: Port conflict detection and resolution.
        output_manager: Output collection and organization.
        lifecycle_manager: Service lifecycle coordination.
        background_monitor: Real-time health monitoring.
        plugin_setup: Plugin initialization state tracking.
        output_registered: Output collection registration state.
    """

    def __init__(
        self,
        env_config_to_test: EnvironmentConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
        target_platform: str = None,
    ):
        """Initialize DockerComposeEnvironment."""
        # First initialize all parent classes including StandardOutputCollectorMixin and IObserver
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )
        # The two templates write each environment value through these filters
        self.jinja_env.filters["export_text"] = _export_text
        self.jinja_env.filters["yaml_text"] = _yaml_text

        # Initialize IObserver explicitly (in case not properly called by super())
        IObserver.__init__(self)

        # Explicitly ensure StandardOutputCollectorMixin is initialized
        # This ensures output_files dictionary is created
        if not hasattr(self, "output_files"):
            self.output_files = {}

        self.logger.debug(
            f"Initializing Docker Compose environment: {env_type}/{env_sub_type} with output dir {output_dir}"
        )
        self.logger.debug(
            f"StandardOutputCollectorMixin initialized, output_files exists: {hasattr(self, 'output_files')}"
        )

        # Docker Compose specific configuration
        self.name = f"docker_compose_{env_sub_type}"
        self.env_name = self.name

        self.env_sub_type = env_sub_type
        self.env_type = env_type
        # True once initialize() takes the project name from network_name.
        self.network_name_is_set = False

        # Initialize template renderer
        self.template_renderer = TemplateRenderer(
            Path(self._plugin_dir) / env_type / env_sub_type / "templates"
        )

        # Initialize network resolver for placeholder resolution
        self.network_resolver = DockerComposeNetworkResolver()

        # Initialize port manager for port conflict resolution. It logs under its
        # own name, so the port_management feature level sets its console lines
        self.port_manager = DockerComposePortManager()

        # Initialize output manager for file operations and output collection
        self.output_manager = DockerComposeOutputManager(
            output_dir=self.output_dir,  # Already a Path object
            logger=self.logger,
            docker_executor=self,  # Pass self for Docker command execution
            output_collector=self,  # Pass self for output collection methods
        )

        self.output_registered = False

        # Why a service's exit ended the wait as a completion (see
        # end_wait_on_completion), or None while no exit has
        self._completion_reason: Optional[str] = None

        # Register as observer for deployment events to enable background
        # monitoring, and for the run's end events to stop it. The registering
        # manager is kept, since initialize() may replace self.event_manager,
        # so the environment unsubscribes from the manager that holds it.
        self._subscribed_event_manager: Optional[EventManager] = None
        if event_manager:
            event_manager.register_observer(
                self,
                event_types=["environment.deployment_completed", *RUN_END_EVENT_TYPES],
            )
            self._subscribed_event_manager = event_manager
            self.logger.debug(
                "DockerComposeEnvironment registered as observer for "
                "deployment_completed and run end events"
            )

    def prepare_environment(self) -> None:
        """Prepare Docker Compose environment with enhanced checks.

        Raises:
            PortConflictException: When a host port of a service is taken.
            RuntimeError: When a service is given the certificate pair and openssl
                cannot be run, fails, or does not end within 30 seconds.
            Exception: What the shared preparation raises, such as an OSError for
                a log folder that cannot be made.
        """
        try:
            # Check disk space before any operations using output manager
            self.output_manager.check_disk_space()

            # Check port availability before starting using port manager; its
            # stale-container cleanup reads the Compose project this test runs as
            self.port_manager.check_port_availability(
                self.services_managers, project_name=self.network_name
            )

        except (PortConflictException, ResourceExhaustionException) as e:
            self.logger.error(f"Pre-deployment check failed: {e}")
            raise  # Re-raise for fast-fail handling

        # Use base implementation which handles common preparation
        super().prepare()

        # Create certificate directories and generate certificates if needed using output manager
        self.output_manager.setup_certificates(self.services_managers)

        # The preparation raised nothing: the plugin is set up
        self.plugin_setup = True
        self.logger.debug(
            "Docker Compose environment preparation completed successfully"
        )

    def generate_environment_services(
        self, paths: Dict[str, str], timestamp: str
    ) -> None:
        """Generate Docker Compose configuration file.

        Each rendered service carries the ``restart`` and ``depends_on`` keys
        its service config sets. The compose file writes each of
        ``COMPOSE_FILE_ENVIRONMENT_KEYS`` once, with its own value, the
        entrypoint exports no service value for them, and one WARNING per
        service names each of them its environments also set.
        Each tester's TEST_IMPL is the implementation names of every
        non-tester service, in configured order, each named once, as text,
        and joined by commas; it replaces the tester's own value, and a
        non-tester's TEST_IMPL is neither read nor set. (An execution
        environment the test enables still sets its own variable in each
        service it wraps.)
        In a test with no non-tester manager each tester keeps the TEST_IMPL
        its own environments give, if any, and one WARNING names the testers
        and each service a tester targets that has no manager.
        The compose file gives no service a user. When
        ``_get_user_mapping_config`` returns one, one WARNING says that Docker
        Compose tests do not use ``docker.user_mapping``.
        After rendering docker-compose.yml it emits a config generated event
        naming the rendered file and the services it holds.
        """
        self.logger.info("Generating Docker Compose configuration")
        # TEST_IMPL tells each tester which implementations it tests: the names
        # of every non-tester service, in configured order, each named once and
        # joined by commas. It is rebuilt on each render and written to testers
        # only. A name that is not text (a plugin's None or a number) is written
        # as its text, so the join cannot fail.
        iut_names = [
            str(service.implementation_name)
            for service in self.services_managers
            if not service.is_tester()
        ]
        test_impl = ",".join(dict.fromkeys(iut_names))
        # Prepare service data with corrected container names for template
        services_with_container_names = []

        if self.services_managers and not iut_names:
            self._warn_testers_keep_their_own_test_impl()

        # Note: execution environment setup runs per service in the loop below,
        # through setup_execution_plugins, before the service's entrypoint is
        # generated. This ensures proper command wrapping for each service.

        # The template expects attributes like service.role, service.service_targets, etc.
        for service in self.services_managers:
            if service.is_tester() and iut_names:
                service.environments["TEST_IMPL"] = test_impl
                self.logger.debug(
                    "Updated TEST_IMPL for %s: %s", service.service_name, test_impl
                )
            services_with_container_names.append(service)
            # Name the service's script from the base script's file name only:
            # entrypoint.sh becomes entrypoint_<service>.sh in the same folder,
            # the file docker-compose.yml mounts, whatever the folder is called.
            base_script = Path(self.rendered_services_network_script_file_path)
            entrypoint_script_path = base_script.with_name(
                f"{base_script.stem}_{service.service_name}{base_script.suffix}"
            )

            # Set up execution environment plugins BEFORE entrypoint generation
            # This ensures wrapper files are created before entrypoint script tries to read them
            if self.execution_environment:
                self.logger.debug(
                    f"Setting up execution environments for service {service.service_name} before entrypoint generation"
                )
                if self.logger.isEnabledFor(logging.DEBUG):
                    self.logger.debug(
                        "Service %s run_cmd before execution env setup: %s",
                        service.service_name,
                        masked_command_text(service.run_cmd),
                    )
                self.setup_execution_plugins_for_service(service, timestamp)
                if self.logger.isEnabledFor(logging.DEBUG):
                    self.logger.debug(
                        "Service %s run_cmd after execution env setup: %s",
                        service.service_name,
                        masked_command_text(service.run_cmd),
                    )

            self.logger.info(
                "Generating entrypoint script for service %s at %s",
                service.service_name,
                entrypoint_script_path,
            )

            # Generate entrypoint script
            self.generate_entrypoint_with_structured_args(
                service,
                paths,
                timestamp,
                entrypoint_script_path,
                entrypoint_script_path,
            )

            # Verify entrypoint script was created
            if not os.path.exists(entrypoint_script_path):
                raise RuntimeError(
                    f"Failed to generate entrypoint script for service {service.service_name}"
                )

        # Get computed target platform from DockerBuilder
        from panther.core.docker_builder import DockerBuilder

        docker_builder = DockerBuilder.get_instance(global_config=self.global_config)
        computed_target_platform = docker_builder.get_target_platform()

        for service in services_with_container_names:
            self._warn_compose_file_environment_keys(service)
        self._warn_user_mapping_is_not_used()

        # Generate docker-compose.yml from template
        self.generate_from_template(
            template_name="docker-compose.yml.jinja",
            paths=paths,
            timestamp=timestamp,
            rendered_out_file=str(self.rendered_services_network_config_file_path),
            out_file=str(self.services_network_config_file_path),
            additional_param={
                "network_name": self.network_name,
                # The label key the port check's stale-container cleanup reads
                "panther_project_label": PANTHER_PROJECT_LABEL,
                "docker_config": (
                    self.global_config.docker
                    if hasattr(self, "global_config") and self.global_config
                    else None
                ),
                "computed_target_platform": computed_target_platform,
                "enable_ipv6": getattr(self.env_config_to_test, "enable_ipv6", False)
                is True,
                "compose_service_keys": {
                    service.service_name: self._compose_service_keys(service)
                    for service in services_with_container_names
                },
                "compose_file_environment_keys": COMPOSE_FILE_ENVIRONMENT_KEYS,
                # The services setup_certificates made the pair for
                "certificate_services": (
                    self.output_manager.services_given_certificates(
                        services_with_container_names
                    )
                ),
                **self._auxiliary_network_render_context(services_with_container_names),
            },
        )

        self.logger.info(
            f"Generated Docker Compose file: {self.rendered_services_network_config_file_path}"
        )
        self.event_emitter.emit_config_generated(
            service_id=self.network_name,
            config_type="docker-compose",
            config_path=str(self.rendered_services_network_config_file_path),
            services_included=[
                service.service_name for service in services_with_container_names
            ],
        )

    @staticmethod
    def _compose_service_keys(service: IServiceManager) -> Dict[str, Any]:
        """Return the compose keys a service's config sets for its rendered service.

        Reads ``restart`` and ``depends_on`` from the service config's
        ``to_docker_service()``. A service whose config has no
        ``to_docker_service`` gets none; ``restart`` is taken only as a string
        and ``depends_on`` only as a non-empty list of strings.

        Every ``depends_on`` name has a manager: setup refuses a service whose
        manager could not be created.

        Args:
            service: The service manager whose ``service_config_to_test`` is read.

        Returns:
            A dictionary holding ``restart`` and ``depends_on`` where set.
        """
        to_docker_service = getattr(
            getattr(service, "service_config_to_test", None), "to_docker_service", None
        )
        docker_service = to_docker_service() if callable(to_docker_service) else None
        if not isinstance(docker_service, dict):
            return {}
        keys: Dict[str, Any] = {}
        restart = docker_service.get("restart")
        if isinstance(restart, str):
            keys["restart"] = restart
        depends_on = docker_service.get("depends_on")
        if (
            isinstance(depends_on, list)
            and depends_on
            and all(isinstance(name, str) for name in depends_on)
        ):
            keys["depends_on"] = list(depends_on)
        return keys

    def _warn_compose_file_environment_keys(self, service: IServiceManager) -> None:
        """Log one WARNING naming each environment key the compose file sets itself.

        docker-compose.yml.jinja writes each of ``COMPOSE_FILE_ENVIRONMENT_KEYS``
        with its own value and skips the service's value for it, and
        entrypoint.sh.jinja exports no service value for it. The line names
        the service and the keys, never their values.

        Args:
            service: The service manager whose ``environments`` is read.
        """
        environments = getattr(service, "environments", None) or {}
        keys = [key for key in COMPOSE_FILE_ENVIRONMENT_KEYS if key in environments]
        if keys:
            self.logger.warning(
                "Service %s sets %s in its environment; the Docker Compose file "
                "sets each of these itself, so the service's value is not used",
                service.service_name,
                ", ".join(keys),
            )

    def _warn_user_mapping_is_not_used(self) -> None:
        """Log one WARNING when ``docker.user_mapping`` gives a user.

        docker-compose.yml.jinja writes no ``user`` key, so each service's
        container runs as its image's own user whatever the setting says. What
        the setting gives is what ``_get_user_mapping_config`` returns. Localhost
        and Shadow do not use it either, and say that their container runs as root.

        Raises:
            RuntimeError: If the setting asks for the host's user, the host has
                no user ids, and ``fallback_to_root`` is false.
        """
        if self._get_user_mapping_config():
            self.logger.warning(
                "docker.user_mapping is set, but Docker Compose tests do not use "
                "it: each service's container runs as its image's own user"
            )

    def _names_the_shell_cannot_export(
        self, service: IServiceManager, run_environment: Dict[str, Any]
    ) -> List[str]:
        """Return the environment names the entrypoint leaves out, warning of each.

        docker-compose.yml.jinja still sets the names of the service's own
        environment.

        Args:
            service: The service manager whose ``environments`` is read.
            run_environment: The run command's own environment.

        Returns:
            Each such name of either environment, once.
        """
        return _names_a_shell_cannot_export(
            service,
            run_environment,
            self.logger,
            left_out_by="the entrypoint",
            of_its_own="; the Docker Compose file still sets it",
        )

    def _warn_testers_keep_their_own_test_impl(self) -> None:
        """Log one WARNING for a test whose service managers are all testers.

        The line names the testers, each name once, and says each keeps the
        TEST_IMPL its own environments give, if any. It also names each
        service a tester's ``protocol.target`` names that has no manager in
        the test, each with the testers that target it, then the testers with
        no target; a blank target counts as no target. When no tester targets
        such a service, it says the test configures no non-tester service for
        its tester or testers.
        """
        # Two managers can share a service name only in a hand-built test:
        # each list below names it once.
        testers = list(
            dict.fromkeys(service.service_name for service in self.services_managers)
        )
        missing: Dict[str, List[str]] = {}
        untargeted: List[str] = []
        for service in self.services_managers:
            name = service.service_name
            config = getattr(service, "service_config_to_test", None)
            target = getattr(getattr(config, "protocol", None), "target", None)
            if not (isinstance(target, str) and target.strip()):
                if name not in untargeted:
                    untargeted.append(name)
            elif target not in testers:
                targeting = missing.setdefault(target, [])
                if name not in targeting:
                    targeting.append(name)
        names = ", ".join(testers)
        if len(testers) > 1:
            keep = (
                f"testers {names} each keep the TEST_IMPL their own environments "
                "give, if any"
            )
            lack = "configures no non-tester service for its testers"
        else:
            keep = (
                f"tester {names} keeps the TEST_IMPL its own environments give, if any"
            )
            lack = "configures no non-tester service for its tester"
        if missing:
            # Each missing service is followed by the testers that target it,
            # and the testers with no target come last, so the text names for
            # each tester only the service it targets.
            named = []
            for target, targeting in missing.items():
                who = "testers" if len(targeting) > 1 else "tester"
                named.append(f"{target} (targeted by {who} {', '.join(targeting)})")
            lack = f"has no service manager for {', '.join(named)}"
            if len(untargeted) > 1:
                lack += f"; testers {', '.join(untargeted)} target no service"
            elif untargeted:
                lack += f"; tester {untargeted[0]} targets no service"
        self.logger.warning("The test %s, so %s", lack, keep)

    def _auxiliary_network_render_context(
        self, services_with_container_names: List[Any]
    ) -> Dict[str, Any]:
        """Build the auxiliary-network slice of the Jinja render context.

        Single source of truth for `aux_network_name` / `aux_network_subnet`:
        falls back to `AuxiliaryNetworkConfig()` defaults so any change to
        those defaults in `config_schema.py` propagates here automatically.

        Also enforces the Path α single-secondary-IP-per-service constraint:
        the Jinja template renders only the first secondary endpoint via
        `(values | list)[0]`, so a service declaring more than one would
        silently lose data. Multi-endpoint support is pending.
        """
        for svc in services_with_container_names:
            secondary = (
                getattr(svc.service_config_to_test, "secondary_endpoints", None) or {}
            )
            if len(secondary) > 1:
                raise ValueError(
                    f"Service {svc.service_name!r} declares "
                    f"{len(secondary)} secondary_endpoints "
                    f"({sorted(secondary.keys())}); the docker_compose plugin "
                    f"currently materializes at most one. Path α single-IP "
                    f"design choice; multi-endpoint support pending."
                )

        aux_cfg: AuxiliaryNetworkConfig = (
            getattr(self.env_config_to_test, "auxiliary_network", None)
            or AuxiliaryNetworkConfig()
        )
        return {
            "aux_network_name": aux_cfg.name,
            "aux_network_subnet": aux_cfg.subnet,
            "any_service_has_secondary_endpoints": any(
                bool(getattr(s.service_config_to_test, "secondary_endpoints", None))
                for s in services_with_container_names
            ),
        }

    def setup_execution_plugins_for_service(
        self, service: IServiceManager, timestamp: str
    ) -> None:
        """Set up execution environment plugins for a single service.

        This method applies execution environment modifications to one service at a time,
        allowing for per-service configuration and direct command wrapping. It
        delegates to ``setup_execution_plugins`` with this one service, so a
        failed setup raises.

        Args:
            service: The service manager to configure with execution environments
            timestamp: Timestamp for this execution (used for file naming)

        Raises:
            Exception: Whatever an execution environment's
                ``setup_environment`` raises, unchanged.
        """
        if not self.execution_environment:
            self.logger.debug(
                f"No execution environments configured for service {service.service_name}"
            )
            return

        self.logger.info(
            f"Setting up execution environment plugins for service {service.service_name}"
        )
        self.setup_execution_plugins(timestamp, services=[service])

    def create_non_critical_command(self, command_lines: list) -> str:
        """Create a non-critical command block from a list of command lines.

        Non-critical commands are marked with a header comment so the entrypoint
        script can allow them to fail without aborting the entire execution.

        Args:
            command_lines: List of command line strings to combine.

        Returns:
            A single string with lines joined by newlines, prefixed by a
            non-critical marker comment. Trailing newlines are stripped.
        """
        # Strip trailing newlines from each line, then remove trailing empty entries
        stripped = [line.rstrip("\n") for line in command_lines]
        while stripped and not stripped[-1]:
            stripped.pop()
        body = "\n".join(stripped)
        return f"# PANTHER_NON_CRITICAL_COMMAND\n{body}"

    def generate_entrypoint_with_structured_args(
        self,
        service: IServiceManager,
        paths: dict[str, str],
        timestamp: str,
        output_path: Path,
        template_path: Path,
    ):
        """Generates an entrypoint script with properly structured and quoted command arguments.

        This method uses a command processor to handle command arguments and environment variables,
        ensuring proper escaping of special characters in shell commands.

        Once the commands are processed, and only when a ``CommandAuditObserver``
        is registered with the environment's event manager, the service sends a
        command generated event of kind ``"final"`` for each non-empty phase
        (``pre_compile`` to ``post_run``), holding the phase's commands before the
        template's own wrapping: each command on its own line, or the run phase's
        dict as text.

        Args:
            service: The service manager instance
            paths: Dictionary of path configurations
            timestamp: Timestamp string
            output_path: Path where the generated entrypoint script will be written
            template_path: A second path the rendered script is written to; the
                template itself is always ``entrypoint.sh.jinja``. The compose
                render passes ``output_path`` here too, so the script is
                written to one file.
        """
        self.logger.debug(
            "Generating entrypoint script for %s with structured arguments",
            service.service_name,
        )

        # Create instances of the command processor and adapter
        command_processor = CommandProcessor()
        adapter = DockerComposeCommandAdapter()

        # Finalize commands to ensure latest implementation is used
        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Service %s run_cmd before finalization: %s",
                service.service_name,
                masked_command_text(service.run_cmd),
            )
        finalized_commands = (
            service.finalize_commands()
            if hasattr(service, "finalize_commands")
            else service.run_cmd
        )
        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Service %s run_cmd after finalization: %s",
                service.service_name,
                masked_command_text(finalized_commands),
            )

        # Execution environment setup now happens BEFORE entrypoint generation
        # in generate_environment_services to ensure wrapper files exist when needed
        self.logger.debug(
            f"Execution environments were set up before entrypoint generation for service {service.service_name}"
        )

        # Apply network resolution to commands before processing
        finalized_commands = self._resolve_network_placeholders_in_commands(
            finalized_commands, service
        )

        # Process commands using the command processor
        processed_commands = command_processor.process_commands(finalized_commands)

        # Apply Docker Compose specific adaptations
        processed_commands = adapter.adapt_commands(processed_commands)

        # Record the commands the entrypoint receives, after the execution
        # environments and placeholder resolution, once per non-empty phase.
        # Only the command audit needs these records, so they are sent only
        # when one is registered; with none, no observer receives them. At the
        # DEBUG log level the experiment's event export also keeps them.
        event_manager = getattr(self, "event_manager", None)
        if (
            hasattr(service, "emit_command_generated")
            and event_manager is not None
            and event_manager.get_observer_by_type(CommandAuditObserver) is not None
        ):
            for phase_key, phase_commands in processed_commands.items():
                text = _final_command_text(phase_commands)
                if text:
                    service.emit_command_generated(
                        phase_key.removesuffix("_cmds").removesuffix("_cmd"),
                        text,
                        command_type="final",
                        log_text=lambda commands=phase_commands: _final_command_text(
                            masked_commands(commands)
                        ),
                    )

        # Get service-specific output file paths
        output_file_paths = {}
        output_redirections = {}
        if hasattr(service, "get_output_file_paths"):
            output_file_paths = service.get_output_file_paths()
            self.logger.debug(
                f"Service {service.service_name} output paths: {output_file_paths}"
            )

        if hasattr(service, "get_standard_redirections"):
            output_redirections = service.get_standard_redirections()
            self.logger.debug(
                f"Service {service.service_name} redirections: {output_redirections}"
            )

        if self.logger.isEnabledFor(logging.DEBUG):
            for phase, pcommand in processed_commands.items():
                if not isinstance(pcommand, list):
                    self.logger.debug(
                        "Processing single command for service '%s' in phase '%s': %s",
                        service.service_name,
                        phase,
                        masked_command_text(pcommand),
                    )
                else:
                    for command in pcommand:
                        self.logger.debug(
                            "Processing command for service '%s' in phase '%s': %s",
                            service.service_name,
                            phase,
                            masked_command_text(command),
                        )

        # Render entrypoint template with structured arguments
        self.logger.debug(
            "Rendering entrypoint template for service '%s' with structured commands",
            service,
        )

        # The status check compares the run time with the run timeout as GNU
        # timeout reads it; timeout gets this reading's text as one quoted word.
        run_command = processed_commands.get("run_cmd") or {}
        run_timeout = run_command.get("timeout")
        run_environment = run_command.get("environment") or {}
        unexportable_names = self._names_the_shell_cannot_export(
            service, run_environment
        )
        # What the entrypoint's logs, traces and environment dumps show in place
        # of a secret; its commands keep the value.
        exported = {
            name: value
            for name, value in run_environment.items()
            if name not in unexportable_names
        }
        variables = _variables_as_written(service, exported, processed_commands)
        secret_bearing = secret_bearing_names(variables)
        # The copies of what docker prints hide the variables of every service
        self.secret_bearing = self.secret_bearing | secret_bearing
        self.output_manager.secret_bearing = self.secret_bearing
        # A command that expands a variable shows a password in its address too
        hiding_names = secret_bearing_names(variables, addresses=True)
        self.cut_from_secrets = self.cut_from_secrets | names_cut_from_secrets(
            variables
        )
        hidden_commands, hiding_functions = _hidden_commands(
            processed_commands, hiding_names
        )
        run_text = _run_command_text(run_command)
        run_shown = shown_command(run_text, hiding_names)
        if not run_shown and _names_one_of(hiding_functions, run_text):
            run_shown = run_text
        environment_dump = environment_dump_command(
            (name for name, _ in variables), secret_bearing
        )
        stops_on_request = writes_reports_after_its_command(service)
        self.generate_from_template(
            "entrypoint.sh.jinja",
            paths,
            timestamp,
            output_path,
            template_path,
            additional_param=service,
            structured_commands=processed_commands,
            output_file_paths=output_file_paths,
            output_redirections=output_redirections,
            service_mtu=self._service_mtu(service),
            compose_file_environment_keys=COMPOSE_FILE_ENVIRONMENT_KEYS,
            unexportable_names=unexportable_names,
            run_timeout=read_run_timeout(run_timeout) if run_timeout else None,
            hidden_commands=hidden_commands,
            hides_commands=any(
                entry["untraced"]
                for entries in hidden_commands.values()
                for entry in entries
            ),
            run_shown=run_shown,
            environment_dump=environment_dump,
            stops_on_request=stops_on_request,
        )
        # The collections go by this note: a teardown must not make commands
        self.output_manager.stops_on_request[service.service_name] = stops_on_request

    @staticmethod
    def _service_mtu(service: IServiceManager) -> int | None:
        """Return the MTU the service's config sets, or None when it sets none.

        ``network.interface`` is not consulted: the MTU goes on the interface
        that holds the service's panther_network address, not a named one.

        Args:
            service: The service manager whose ``service_config_to_test`` is read.

        Returns:
            The ``network.mtu`` integer, or None when the service has no
            ``network`` section or its ``mtu`` is not an integer.
        """
        service_config = getattr(service, "service_config_to_test", None)
        network = getattr(service_config, "network", None)
        mtu = getattr(network, "mtu", None)
        if isinstance(mtu, int) and not isinstance(mtu, bool):
            return mtu
        return None

    def _do_teardown_environment(self) -> None:
        """Implementation of environment teardown for Docker Compose."""
        if hasattr(self, "lifecycle_manager") and self.lifecycle_manager:
            # Stop background monitoring if active
            self.remove_service_monitoring()
            self.lifecycle_manager.teardown_services()
        else:
            self.logger.warning(
                "Lifecycle manager not available for teardown, skipping service shutdown"
            )
            raise RuntimeError(
                "Lifecycle manager not available for teardown, cannot stop services"
            )

    def initialize(self, test_config, output_dir, event_manager, global_config):
        """Initialize the Docker Compose environment."""
        # Only update output_dir if not already set or if it's different
        # This prevents path duplication when execution environments are present
        incoming_output_dir = Path(output_dir)

        if not hasattr(self, "output_dir") or self.output_dir != incoming_output_dir:
            self.output_dir = incoming_output_dir
            self.log_dirs = self.output_dir / "logs"

            # Reconstruct paths only if output_dir changed - use resolve() for absolute paths
            self.rendered_services_network_script_file_path = (
                self.output_dir / "entrypoint.sh"
            ).resolve()
            self.services_network_config_file_path = (
                self.output_dir / f"{self.env_sub_type}.generated.yml"
            ).resolve()
            self.rendered_services_network_config_file_path = (
                self.output_dir / f"{self.env_sub_type}.yml"
            ).resolve()

            self.logger.debug(
                f"Updated Docker Compose paths with output_dir: {self.output_dir}"
            )
            self.logger.debug(
                f"Resolved docker_compose.yml path: {self.rendered_services_network_config_file_path}"
            )

        # Always update these attributes
        self.event_manager = event_manager

        self.logger.debug(
            f"Initialized Docker Compose environment with config file: {self.services_network_config_file_path}"
        )

        if not hasattr(self, "test_config"):
            self.test_config = test_config
        if not hasattr(self, "global_config"):
            self.global_config = global_config

        # Override timeout from environment config
        self.timeout = self.env_config_to_test.deploy_timeout
        self.logger.debug(
            f"Deploy timeout set to {self.timeout}s from environment config"
        )

        # Auto-scale timeout when execution environments (strace, gdb, etc.)
        # are present, since debug images are significantly larger and slower
        # to start, especially under platform emulation (e.g. amd64 on ARM).
        if self.execution_environment:
            multiplier = getattr(
                self.env_config_to_test, "deploy_timeout_debug_multiplier", 2.0
            )
            if multiplier != 1.0:
                original_timeout = self.timeout
                self.timeout = int(self.timeout * multiplier)
                env_types = [
                    getattr(ee, "env_sub_type", type(ee).__name__)
                    for ee in self.execution_environment
                ]
                self.logger.info(
                    f"Execution environments detected ({env_types}): "
                    f"deploy timeout scaled {original_timeout}s -> {self.timeout}s "
                    f"(multiplier={multiplier})"
                )

        # The Docker Compose project name: the configured network_name when one
        # is set (a non-empty string; a mocked config counts as unset), else the
        # output directory basename, "<index>_<test name>", which differs
        # between the tests of one experiment but not between runs of one
        # config. Either is sanitized for Docker naming rules (lowercase
        # alphanumeric + hyphens); the config's validator admits only names
        # the sanitizer leaves unchanged.
        configured_name = getattr(self.env_config_to_test, "network_name", None)
        self.network_name_is_set = (
            isinstance(configured_name, str) and configured_name != ""
        )
        if self.network_name_is_set:
            name_source = "network_name"
            experiment_name = configured_name
        else:
            name_source = "output dir"
            experiment_name = str(self.output_dir).split("/")[-1]
        sanitized_name = re.sub(r"[^a-z0-9-]", "-", experiment_name.lower())
        sanitized_name = re.sub(r"^[^a-z0-9]+", "", sanitized_name)
        sanitized_name = re.sub(r"-+", "-", sanitized_name).rstrip("-")
        if sanitized_name:
            _reserved = {"default", "host", "bridge", "none"}
            if sanitized_name in _reserved:
                sanitized_name = f"panther-{sanitized_name}"
                self.logger.warning(
                    "Network name was Docker-reserved, prefixed: '%s'",
                    sanitized_name,
                )
            _max_len = 64
            if len(sanitized_name) > _max_len:
                sanitized_name = sanitized_name[:_max_len].rstrip("-")
                self.logger.warning(
                    "Network name truncated to %d chars: '%s'",
                    _max_len,
                    sanitized_name,
                )
            self.network_name = sanitized_name
            self.logger.debug(
                "Docker Compose project name set to '%s' (from %s: %s)",
                self.network_name,
                name_source,
                experiment_name,
            )

        # Initialize lifecycle manager now that all required variables are set
        if hasattr(self, "services_managers") and self.services_managers:
            self.lifecycle_manager = DockerComposeLifecycleManager(
                services_managers=self.services_managers,
                network_name=self.network_name,
                config_file_path=self.rendered_services_network_config_file_path,
                output_dir=self.output_dir,  # Already a Path object
                timeout=self.timeout,
                docker_executor=self,  # Pass self for Docker command execution
                status_monitor=self,  # Pass self for status monitoring
                port_manager=self.port_manager,
                output_manager=self.output_manager,
                logger=self.logger,
                sweep_by_prefix=not self.network_name_is_set,
            )
            self.logger.debug("Lifecycle manager initialized")
        else:
            self.logger.debug(
                "Lifecycle manager initialization deferred - services not yet available"
            )

    def handle_event(self, event: BaseEvent):
        """Handle an event for the Docker Compose environment.

        The event's type (``event.get_type()``) decides: a deployment completed
        event starts background monitoring; a run end event (one of
        ``RUN_END_EVENT_TYPES``) stops the background monitor and unsubscribes
        the environment from its event manager; any other event is ignored.

        Args:
            event: The event received.
        """
        self.logger.debug(
            f"DockerCompose handle_event called with event: {getattr(event, 'name', 'unknown')} (type: {type(event).__name__})"
        )
        event_type = event.get_type()

        # Check for deployment completed event to start background monitoring
        if event_type == "environment.deployment_completed":
            self.logger.info(f"Received deployment_completed event: {event}")
            self._start_background_monitoring_after_deployment()
        # The run's end events stop background monitoring
        elif event_type in RUN_END_EVENT_TYPES:
            self.logger.info(
                f"Received experiment end event: {event_type} - "
                "stopping background monitoring"
            )
            self._stop_background_monitoring_on_experiment_end()
            self._unsubscribe_from_events()
        else:
            self.logger.debug(f"Ignoring event: {event_type}")
        # No other special event handling needed beyond base class

    def on_event(self, event: BaseEvent):
        """IObserver interface method - delegates to handle_event."""
        self.handle_event(event)

    def teardown_environment(self) -> None:
        """Tear the environment down, once the test is graded or has failed.

        The output manager is told first: from then on it may ask any command
        under a reporting tool to stop.
        """
        self.output_manager.test_is_over = True
        super().teardown_environment()

    def _teardown_environment(self) -> None:
        """Perform Docker Compose specific teardown with background monitor cleanup."""
        self.logger.info("Tearing down Docker Compose environment")

        # Perform final output registration while containers are still running using output manager
        self.output_manager.perform_final_output_registration(self.services_managers)

        # Stop background monitoring if active
        if hasattr(self, "background_monitor") and self.background_monitor:
            self.logger.info("Stopping background service monitoring...")
            self.background_monitor.stop_monitoring()

        # Before the compose teardown, which can fail, so that a torn-down
        # environment hears no later event
        self._unsubscribe_from_events()

        if os.path.exists(self.rendered_services_network_config_file_path):
            try:
                self.lifecycle_manager.teardown_services()
            except Exception as e:
                self.logger.error(f"Error during Docker Compose teardown: {e}")

    def _get_service_log_directory(self, service_name: str) -> Path:
        """Get the log directory path for a specific service.

        This method delegates to the output manager for consistent path handling.
        """
        if hasattr(self, "output_manager") and self.output_manager:
            return self.output_manager.get_service_log_directory(service_name)
        else:
            # Fallback for cases where output manager isn't available
            return self.output_dir / "logs" / service_name

    def launch_environment_services(self) -> None:
        """Launch Docker Compose services using lifecycle manager.

        This method delegates to the lifecycle manager for service launch operations.
        """
        self.logger.info("Launching Docker Compose services")
        # Ensure lifecycle manager is initialized before use
        if not hasattr(self, "lifecycle_manager") or not self.lifecycle_manager:
            self._ensure_lifecycle_manager_initialized()

        if hasattr(self, "lifecycle_manager") and self.lifecycle_manager:
            self.deploy_services_monitoring()  # Deploy services first
            self.lifecycle_manager.launch_services()
        else:
            raise RuntimeError("Lifecycle manager not available for service launch")

    def deploy_services_monitoring(self) -> bool:
        """Deploy services in Docker Compose environment.

        For Docker Compose, services are already deployed when launched.
        This method handles any post-launch deployment tasks.

        Note: Background monitoring is now started after deployment completion
        via event handler to avoid race conditions.

        Returns:
            bool: True if services are successfully deployed and running
        """
        # Background monitoring will be started via deployment_completed event
        # to ensure containers are fully ready before health checks begin
        return True

    def remove_service_monitoring(self) -> None:
        """Remove service monitoring for Docker Compose environment.

        This method stops the background service monitor if it exists.
        """
        if hasattr(self, "background_monitor") and self.background_monitor:
            self.logger.info(
                "Stopping background service monitoring for Docker Compose services"
            )
            self.background_monitor.stop_monitoring()
            self.background_monitor = None
        else:
            self.logger.debug(
                "No background service monitor to stop for Docker Compose services"
            )

    def end_wait_on_completion(self, reason: str) -> None:
        """End the test's wait because a service finished, sending no error.

        A tester's exit, or a planned exit in a test with no tester, completes
        the test. The executor's wait ends as it does for an early-termination
        request (see :meth:`should_terminate_early`), but no
        ``early_termination`` environment error is sent, so the run is not
        marked as finished early. A failure still ends the wait through
        ``request_early_termination``, which sends that error.

        Args:
            reason: Why the wait ends, such as "Tester 'x' exited (code 0)".
        """
        self._completion_reason = reason

    def should_terminate_early(self) -> bool:
        """Whether the test's wait ends now.

        Returns:
            True once a service's exit completed the test (see
            :meth:`end_wait_on_completion`) or an early termination was
            requested.
        """
        return self._completion_reason is not None or super().should_terminate_early()

    def _stop_background_monitoring_on_experiment_end(self) -> None:
        """Stop background monitoring when experiment ends.

        This method ensures monitoring threads are cleaned up when experiments
        complete, preventing hanging background monitoring loops.
        """
        if hasattr(self, "background_monitor") and self.background_monitor:
            self.logger.info(
                "Experiment ended - proactively stopping background monitoring"
            )
            try:
                self.background_monitor.stop_monitoring()
                self.background_monitor = None
                self.logger.info(
                    "Background monitoring stopped due to experiment completion"
                )
            except Exception as e:
                self.logger.warning(
                    f"Error stopping background monitoring on experiment end: {e}"
                )
        else:
            self.logger.debug("No background monitor active to stop on experiment end")

    def _unsubscribe_from_events(self) -> None:
        """Unsubscribe the environment from the event manager it registered with.

        A second call does nothing, nor does a call on an environment that
        never registered.
        """
        event_manager = getattr(self, "_subscribed_event_manager", None)
        if event_manager is None:
            return
        event_manager.unregister_observer(self)
        self._subscribed_event_manager = None
        self.logger.debug("DockerComposeEnvironment unsubscribed from events")

    def _start_background_monitoring_after_deployment(self) -> None:
        """Start background monitoring after deployment is completed.

        This method is called when deployment_completed event is received
        to ensure containers are fully ready before health checks begin.
        An environment whose services were never set (its initialize() raised,
        so it was never set up) starts no monitor.
        """
        if self.services_managers is None:
            self.logger.debug(
                "Deployment completed event for an environment that was never "
                "set up: no background monitor started"
            )
            return
        enable_background = self.env_config_to_test.enable_background_monitoring

        if (
            enable_background
            and hasattr(self, "background_monitor")
            and self.background_monitor
        ):
            self.logger.info(
                "Background monitoring is already active for Docker Compose services"
            )
        elif enable_background:
            # Initialize background service monitor now that deployment is complete
            self.logger.info(
                "Starting background service monitoring for Docker Compose services after deployment completion"
            )
            self.background_monitor = BackgroundServiceMonitor(
                docker_compose_env=self,
                services=[sm.service_name for sm in self.services_managers],
                config=self.config.network_environment,
                testers=[
                    sm.service_name for sm in self.services_managers if sm.is_tester()
                ],
            )
            self.background_monitor.start_monitoring()
        else:
            self.logger.debug(
                "Background monitoring is disabled, skipping monitor startup"
            )

    def _ensure_lifecycle_manager_initialized(self) -> None:
        """Ensure lifecycle manager is initialized when needed.

        This method initializes the lifecycle manager if it hasn't been created yet
        and all required dependencies are available.
        """
        # Check if we have all required attributes for lifecycle manager initialization
        required_attrs = [
            "services_managers",
            "network_name",
            "rendered_services_network_config_file_path",
            "output_dir",
            "timeout",
            "port_manager",
            "output_manager",
            "logger",
        ]

        if missing_attrs := [
            attr for attr in required_attrs if not hasattr(self, attr)
        ]:
            self.logger.error(
                f"Cannot initialize lifecycle manager - missing attributes: {missing_attrs}"
            )
            raise RuntimeError(
                f"Missing required attributes for lifecycle manager: {missing_attrs}"
            )

        if not self.services_managers:
            raise RuntimeError(
                "Cannot initialize lifecycle manager - no services managers available"
            )

        # Initialize lifecycle manager
        self.logger.debug(
            f"Initializing lifecycle manager with config_file_path: {self.rendered_services_network_config_file_path}"
        )
        self.logger.debug(
            f"Initializing lifecycle manager with output_dir: {self.output_dir}"
        )

        self.lifecycle_manager = DockerComposeLifecycleManager(
            services_managers=self.services_managers,
            network_name=self.network_name,
            config_file_path=self.rendered_services_network_config_file_path,
            output_dir=self.output_dir,  # Already a Path object
            timeout=self.timeout,
            docker_executor=self,  # Pass self for Docker command execution
            status_monitor=self,  # Pass self for status monitoring
            port_manager=self.port_manager,
            output_manager=self.output_manager,
            logger=self.logger,
            sweep_by_prefix=not self.network_name_is_set,
        )
        self.logger.debug("Lifecycle manager initialized on-demand")

    def _extract_service_environment_variables(self) -> dict:
        """Extract service environment variables using lifecycle manager.

        This method delegates to the lifecycle manager for environment variable extraction.
        """
        # Ensure lifecycle manager is initialized before use
        if not hasattr(self, "lifecycle_manager") or not self.lifecycle_manager:
            try:
                self._ensure_lifecycle_manager_initialized()
            except RuntimeError as e:
                # If initialization fails, use fallback
                self.logger.warning(
                    f"Failed to initialize lifecycle manager for environment variable extraction: {e}"
                )
                return {}

        if hasattr(self, "lifecycle_manager") and self.lifecycle_manager:
            return self.lifecycle_manager.extract_service_environment_variables()
        else:
            # Fallback for cases where lifecycle manager isn't available
            self.logger.warning(
                "Lifecycle manager not available for environment variable extraction"
            )
            return {}

    def _get_service_ip(self, service_name: str) -> str:
        """Get IP address for a service in Docker Compose environment.

        Docker Compose uses service names for internal DNS resolution,
        so we return the service name which Docker will resolve to the
        appropriate container IP.

        Args:
            service_name: Name of the service

        Returns:
            Service name (Docker DNS will resolve this)
        """
        # In Docker Compose, services can reach each other by service name
        # Docker's internal DNS handles the resolution
        return service_name

    def _resolve_network_placeholders_in_commands(
        self, commands: Dict[str, List[str]], service: IServiceManager
    ) -> Dict[str, List[str]]:
        """Resolve network placeholders in service commands.

        Args:
            commands: Dictionary of command lists by phase
            service: Service manager instance

        Returns:
            Commands with network placeholders resolved
        """
        try:
            # Create resolution context
            service_managers = {s.service_name: s for s in self.services_managers}
            context = self.network_resolver.create_resolution_context(
                "docker_compose", service_managers
            )

            self.network_resolver.populate_service_network_info(context)

            resolved_commands = self._resolve_placeholders_in_phases(commands, context)

            self.logger.debug(
                f"Resolved network placeholders for service {service.service_name}"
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
                    "Resolved command: %s -> %s",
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
