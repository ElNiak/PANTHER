"""Ping-Pong service implementation for MiniP protocol testing.

This module provides a ping-pong service implementation for testing
MiniP protocol functionality within the PANTHER framework.
"""

import copy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

from panther.config.core.models import ProtocolConfig
from panther.core.command_processor.builders import ServiceCommandBuilder
from panther.core.command_processor.models import ShellCommand
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.core.exceptions.error_handler_mixin import ErrorHandlerMixin
from panther.core.utils.string_representation_mixin import StringRepresentationMixin
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.services.iut.implementation_interface import IImplementationManager
from panther.plugins.services.iut.iut_event_mixin import IUTManagerEventMixin
from panther.plugins.services.iut.iut_service_manager_mixin import (
    IUTServiceManagerMixin,
)
from panther.plugins.services.iut.minip.ping_pong.config_schema import PingPongConfig

if TYPE_CHECKING:
    from panther.plugins.plugin_manager import PluginManager

# Keeps the first IPv4 address of the lines it reads, one address a line.
FIRST_IPV4 = "grep -m 1 -E '^[0-9]+([.][0-9]+){3}$'"


@register_plugin(
    plugin_type=PluginType.IUT,
    name="ping_pong",
    version="1.0.0",
    description="Ping-Pong implementation for MiniP protocol testing",
    author="PANTHER Team",
    dependencies=["docker"],
    supported_protocols=["minip"],
    capabilities=["ping_pong", "basic_networking"],
    external_dependencies=["docker"],
)
class PingPongServiceManager(
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IUTManagerEventMixin,
    ErrorHandlerMixin,
    IImplementationManager,
    StringRepresentationMixin,
):
    """Service manager for Ping-Pong protocol implementation."""

    def __init__(  # noqa: D107
        self,
        service_config_to_test: PingPongConfig,
        service_type: str,
        protocol: ProtocolConfig,
        implementation_name: str,
        event_manager=None,
        **kwargs,
    ):
        super().__init__(
            service_config_to_test,
            service_type,
            protocol,
            implementation_name,
            event_manager,
            **kwargs,
        )
        # Use the new template method for standard initialization
        self.standard_iut_initialization(
            service_config_to_test,
            service_type,
            protocol,
            implementation_name,
            event_manager,
            plugin_dir=Path(__file__).parent,
        )

    def generate_pre_compile_commands(self) -> List[Union[str, ShellCommand]]:
        """Add the address lookup to the pre-compile commands every service has.

        The lookup is one multi-line command that starts with an assignment, so
        the Docker Compose entrypoint evaluates it in its own shell and the run
        command can read TARGET_IP. The containers start together, so the target
        is looked up until it answers, in at most 30 rounds one second apart; a
        resolver that hangs adds its own time. A service without a target, such
        as the server, looks up its own address only.

        A name without an IPv4 address is logged as not resolved, and the
        service still starts: a client without its peer's address gets a bare
        -i.

        Returns:
            The parent's commands, then the lookup.
        """
        # Get base commands from parent
        base_commands = super().generate_pre_compile_commands()

        # Add IP resolution commands
        target = self.service_targets
        setup_log = "/app/logs/ivy_setup.log"
        lines = [f"IVY_IP=$(hostname -I | tr ' ' '\\n' | {FIRST_IPV4})"]
        if target:
            lines += [
                "for lookup in {1..30}",
                "do",
                f"  TARGET_IP=$(getent ahostsv4 {target} | awk '{{print $1}}'"
                f" | {FIRST_IPV4})",
                '  [ -n "$TARGET_IP" ] ||'
                f" TARGET_IP=$(getent hosts {target} | awk '{{print $1}}'"
                f" | {FIRST_IPV4})",
                '  [ -z "$TARGET_IP" ] || break',
                '  [ "$lookup" -eq 30 ] || sleep 1',
                "done",
            ]
        addresses = [(target, "TARGET_IP")] if target else []
        addresses.append((self.service_name, "IVY_IP"))
        for name, variable in addresses:
            lines += [
                f'if [ -n "${variable}" ]',
                "then",
                f'  echo "Resolved {name} IP - ${variable}" >> {setup_log}',
                "else",
                f'  echo "Could not resolve {name}: no IPv4 address"'
                f" >> {setup_log}",
                "fi",
            ]

        # Add function definitions
        # TODO: check from panther_ivy -> Wrong here
        lines += [
            "ip_to_hex() {",
            """  echo "$1" | awk -F. '{printf("%02X%02X%02X%02X", $1, $2, $3, $4)}'""",
            "}",
            "ip_to_decimal() {",
            """  echo "$1" | awk -F. '{printf("%.0f", ($1 * 256 * 256 * 256)"""
            " + ($2 * 256 * 256) + ($3 * 256) + $4)}'",
            "}",
        ]

        # Add IP conversion commands
        for name, variable in addresses:
            lines += [
                f'if [ -n "${variable}" ]',
                "then",
                f'  {variable}_HEX=$(ip_to_decimal "${variable}")',
                f'  echo "Resolved {name} IP in hex - ${variable}_HEX"'
                f" >> {setup_log}",
                "fi",
            ]

        builder = ServiceCommandBuilder(self.role)
        builder.add_command("\n".join(lines), is_multiline=True)
        return base_commands + builder.build_commands()

    def generate_run_command(self):
        """Generates the run command using structured command building."""
        self.emit_command_generation_started("run")

        cmd_args = self.generate_deployment_commands()

        # Notify service event
        self.notify_service_event(
            "run_command_generated",
            service_id=self.implementation_name,
            service_name=self.service_name,
            details={
                "role": (
                    self.role.name if hasattr(self.role, "name") else str(self.role)
                ),
            },
        )

        run_command = {
            "working_dir": self.working_dir,
            "command_binary": self._role_parameters()["binary"]["name"],
            "command_args": cmd_args,
            "timeout": self.service_config_to_test.timeout,
            "environment": {},
        }

        self.emit_command_generated("run", str(run_command))

        return run_command

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get phase-based output patterns for Ping-Pong service.

        Returns:
            List of (output_type, filename_pattern) tuples organized by execution phases
        """
        return [
            # Pre-compile phase outputs
            ("pre_compile_stdout", "pre-compile/stdout.log"),
            ("pre_compile_stderr", "pre-compile/stderr.log"),
            # Compile phase outputs
            ("compile_stdout", "compile/stdout.log"),
            ("compile_stderr", "compile/stderr.log"),
            # Post-compile phase outputs
            ("post_compile_stdout", "post-compile/stdout.log"),
            ("post_compile_stderr", "post-compile/stderr.log"),
            # Pre-run phase outputs
            ("pre_run_stdout", "pre-run/stdout.log"),
            ("pre_run_stderr", "pre-run/stderr.log"),
            # Runtime phase outputs (main execution)
            ("runtime_stdout", "runtime/stdout.log"),
            ("runtime_stderr", "runtime/stderr.log"),
            # Post-run phase outputs
            ("post_run_stdout", "post-run/stdout.log"),
            ("post_run_stderr", "post-run/stderr.log"),
            # Test phase outputs
            ("test_stdout", "test/stdout.log"),
            ("test_stderr", "test/stderr.log"),
            # Artifacts - protocol-specific files organized by type
            ("minip_logs", "artifacts/miniP_*.log"),
            ("ping_pong_data", "artifacts/ping_pong_*.dat"),
            ("pcap", "{service_name}.pcap"),
            ("ivy_setup", "artifacts/ivy_setup.log"),
            ("analysis", "artifacts/analysis_{service_name}.json"),
        ]

    def generate_post_run_commands(self):
        """Generates post-run commands with phase-based output organization."""
        commands = super().generate_post_run_commands()
        # Create artifacts directory
        commands.append("mkdir -p /app/logs/artifacts;")
        # Copy MiniP logs to artifacts (not root logs)
        commands.append(
            "cp /opt/ping-pong/miniP_* /app/logs/artifacts/ 2>/dev/null || true"
        )
        # Copy any ping-pong specific data files
        commands.append(
            "find /tmp -name 'ping_pong_*.dat' -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;"
        )
        # Copy ivy setup logs to artifacts
        commands.append(
            "cp /app/logs/ivy_setup.log /app/logs/artifacts/ 2>/dev/null || true"
        )
        return commands

    def _do_prepare(self, plugin_manager: "Optional[PluginManager]" = None):
        """Simplified prepare method - just delegate to the enhanced mixin.

        The ServiceManagerDockerMixin now handles:
        - Building base image only once per experiment
        - Building service-specific image
        - Proper event emission
        - Error handling
        - Command initialization (if initialize_commands exists)

        Args:
            plugin_manager: Optional plugin manager for Docker operations
        """
        super().prepare(plugin_manager)

    def _role_parameters(self) -> Dict[str, Any]:
        """Return a copy of the version config's block for this service's role.

        A loaded service of a known protocol has a version_config here; without
        one, or without this role's block in it, the block comes from the typed
        version.

        Returns:
            Dict[str, Any]: The role's binary, network and logging settings.
        """
        version_config = self.service_config_to_test.implementation.version_config or {}
        parameters = version_config.get(self.role) or getattr(
            self.service_config_to_test.version, self.role
        )
        return copy.deepcopy(parameters)

    def generate_deployment_commands(self) -> str:
        """Render the program's arguments from the role's command template.

        Returns:
            str: The arguments; the client's address is $TARGET_IP, which the
            entrypoint's shell expands.
        """
        self.logger.debug(
            "Generating deployment commands for service: %s with service parameters: %s",
            self.service_name,
            self.service_config_to_test,
        )

        self.logger.debug(
            "Role: %s, Version: %s",
            self.role.name if hasattr(self.role, "name") else self.role,
            self.service_version,
        )

        params = self._role_parameters()
        params["target"] = "$TARGET_IP"
        self.working_dir = params["binary"]["dir"]

        return self.template_renderer.render_structured_command(
            self.role, params, [], {}
        ).command
