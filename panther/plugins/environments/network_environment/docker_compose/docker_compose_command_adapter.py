"""Docker Compose specific command adapter for PANTHER framework.

This module provides an adapter that adapts commands for Docker Compose environments.
"""

import logging
import re
from typing import Any, Dict

from panther.core.command_processor import (
    IEnvironmentCommandAdapter,
    ShellCommand,
    masked_command_text,
)


class DockerComposeCommandAdapter(IEnvironmentCommandAdapter):
    """Docker Compose specific command adapter."""

    def adapt_commands(self, commands: Dict[str, Any]) -> Dict[str, ShellCommand]:
        """Adapt commands for Docker Compose environment.

        This performs any Docker Compose specific transformations needed
        for the environment.

        Args:
            commands: Processed commands

        Returns:
            Docker Compose adapted commands
        """
        # Process each command phase
        adapted_commands = {}

        # Debug logging

        logger = logging.getLogger(__name__)
        debug = logger.isEnabledFor(logging.DEBUG)
        logger.debug(
            "DockerComposeCommandAdapter processing commands: %s", commands.keys()
        )

        if isinstance(commands, ShellCommand):
            # If commands is a single ShellCommand, adapt it directly
            if debug:
                logger.debug(
                    "Processing single ShellCommand: %s", masked_command_text(commands)
                )
            return self._process_command(commands)
        for phase, cmd_list in commands.items():
            if isinstance(cmd_list, list):
                # Process each command in the list
                if debug:
                    logger.debug(
                        "Processing phase '%s' with commands: %s",
                        phase,
                        masked_command_text(cmd_list),
                    )
                adapted_commands[phase] = [
                    self._process_command(cmd) for cmd in cmd_list
                ]
            elif isinstance(cmd_list, ShellCommand):
                # Process single ShellCommand
                if debug:
                    logger.debug(
                        "Processing phase '%s' with single ShellCommand: %s",
                        phase,
                        masked_command_text(cmd_list),
                    )
                adapted_commands[phase] = self._process_command(cmd_list)
            elif isinstance(cmd_list, str):
                if debug:
                    logger.debug(
                        "Processing phase '%s' with string command: %s",
                        phase,
                        masked_command_text(cmd_list),
                    )
                adapted_commands[phase] = ShellCommand.from_string(cmd_list)
            elif phase == "run_cmd":
                # Handle structured command dictionaries for run_cmd phase
                if debug:
                    logger.debug(
                        "Processing phase '%s' with structured command dict: %s",
                        phase,
                        masked_command_text(cmd_list),
                    )
                # Keep the structured run_cmd mapping as it is: entrypoint.sh.jinja
                # reads its keys
                adapted_commands[phase] = cmd_list
            else:
                logger.warning(
                    "Unexpected command type in phase '%s': %s", phase, type(cmd_list)
                )
                # For other types, just keep as is
                adapted_commands[phase] = cmd_list

        return adapted_commands

    def _process_command(self, cmd):
        """Process individual command to identify its type."""
        logger = logging.getLogger(__name__)
        if logger.isEnabledFor(logging.DEBUG):
            shown = masked_command_text(cmd)
            logger.debug(
                "Processing command: %s - %s",
                type(cmd),
                f"{shown[:10]}..." if isinstance(cmd, str) else shown,
            )
        if isinstance(cmd, ShellCommand):
            # Check if it's a variable assignment
            if self._is_variable_assignment(cmd.raw_command):
                cmd.is_variable_assignment = True
                cmd.is_shell_builtin = False  # Override to handle differently
            return cmd
        elif isinstance(cmd, str):
            return ShellCommand.from_string(cmd)
        return cmd

    def _is_variable_assignment(self, cmd_str: str) -> bool:
        """Check if a command is a variable assignment.

        Variable assignments have the pattern: VAR=value or VAR=$(command)
        """
        # Pattern matches: VARNAME=value or VARNAME=$(...)
        pattern = r"^\s*[A-Za-z_][A-Za-z0-9_]*=.*"
        return bool(re.match(pattern, cmd_str.strip()))
