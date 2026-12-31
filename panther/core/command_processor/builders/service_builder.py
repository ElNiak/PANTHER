"""Service Command Builder.

Extends ``CommandBuilder`` to accumulate ``ShellCommand`` objects for a
service's command phases via ``add_command`` and ``build_commands``, and to
hand them to a ``CommandProcessor`` (``process``, ``process_commands``).

Includes built-in syntax validation through ``CommandValidator`` and
redirection-syntax checks so template-generation bugs are caught early
(logged as warnings, non-breaking for backward compatibility). A single-line
command with unbalanced brackets or a trailing backslash is reported as a
structure warning.

Example:
    ::

        from panther.core.command_processor.builders import ServiceCommandBuilder
        from panther.config.core.models import ProtocolRole

        builder = ServiceCommandBuilder(role=ProtocolRole.SERVER)
        builder.add_command("mkdir -p /app/logs", description="Create log dir")
        commands = builder.build_commands()
"""

import logging
import re
from typing import Any, Callable, Dict, List, Optional

from panther.config.core.models import ProtocolRole
from panther.core.command_processor.builders import CommandBuilder
from panther.core.command_processor.core.processor import CommandProcessor
from panther.core.command_processor.core.shell_reader import read_shell
from panther.core.command_processor.core.validator import CommandValidator
from panther.core.command_processor.models.shell_command import ShellCommand
from panther.core.command_processor.utils.shell_utils import validate_redirection_syntax
from panther.core.command_processor.utils.summarizer import masked_command_text

# The validator's remark that quotes names of the command, up to the names
_UNQUOTED_VARIABLES = "Unquoted variables detected: "


def _names_shown(
    names: List[str], command: str, join: Callable[[List[str]], str] = str
) -> str:
    """Return the names a remark quotes from a command, without a secret's part.

    Args:
        names: The names, as they stand in the command.
        command: The command.
        join: Makes the text of a list of names.

    Returns:
        The text of the names that still stand in the masked command, then how
        many do not.
    """
    shown = masked_command_text(command)
    kept = [
        name
        for name in names
        # Not $word in $words
        if re.search(rf"{re.escape(name)}(?!(?<=\w)\w)", shown, re.ASCII)
    ]
    if len(kept) == len(names):
        return join(names)
    note = f"({len(names) - len(kept)} left out, masked in the command)"
    return f"{join(kept)} {note}" if kept else note


class ServiceCommandBuilder(CommandBuilder):
    """Specialized command builder for service managers with common patterns.

    Handles both command arguments (for main executables via inherited
    ``add_argument``) and shell commands (for setup, preparation, etc. via
    ``add_command``/``build_commands``).

    Args:
        role: The ``ProtocolRole`` (SERVER or CLIENT) of the service the
            commands are built for.
    """

    def __init__(self, role: ProtocolRole):
        """Start an empty command list for a service of the given role."""
        super().__init__()
        self.role = role
        self._shell_commands: List[ShellCommand] = []
        self._validator = CommandValidator()
        self._logger = logging.getLogger(__name__)

    def add_command(
        self,
        command: str,
        description: Optional[str] = None,
        is_function_definition: bool = False,
        is_multiline: bool = False,
        is_critical: bool = True,
        is_variable_assignment: bool = False,
        is_function_call: bool = False,
        is_environment_variable_assignment: bool = False,
        working_dir: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        validate_syntax: bool = True,
    ) -> "ServiceCommandBuilder":
        """Add a shell command to the command list.

        Args:
            command: The shell command string
            description: Optional description of the command
            is_function_definition: Whether this is a shell function definition
            is_multiline: Whether this command spans multiple lines
            is_critical: Whether failure should halt execution
            is_variable_assignment: Whether this is a variable assignment
            is_function_call: Whether this is a function call
            is_environment_variable_assignment: Whether this is explicitly an
                environment variable assignment
            working_dir: Working directory for command execution; stored as
                the command's ``metadata.working_directory``. Only the Docker
                Compose entrypoint reads it, and changes into it before the
                command; the Shadow and Localhost environments do not read it.
            environment: Environment variables for the command; stored as the
                command's ``metadata.environment``, which no environment reads
            timeout: Command timeout in seconds; stored as the command's
                ``metadata.timeout``, which no environment reads
            validate_syntax: Whether to validate shell syntax (default: True)

        Returns:
            Self for method chaining
        """
        # Validate command syntax if requested
        if validate_syntax:
            self._validate_command_syntax(command)

        shell_cmd = ShellCommand(
            command=command,
            description=description
            or f"Command: {command[:40]}{'...' if len(command) > 40 else ''}",
            is_function_definition=is_function_definition,
            is_multiline=is_multiline,
            is_critical=is_critical,
            is_variable_assignment=is_variable_assignment,
            is_function_call=is_function_call,
            working_directory=working_dir,
            environment=environment or {},
            is_environment_variable_assignment=is_environment_variable_assignment,
            timeout=timeout,
        )
        self._shell_commands.append(shell_cmd)
        return self

    def build_commands(self) -> List[ShellCommand]:
        """Build and return the shell commands.

        Returns:
            List of ShellCommand objects
        """
        return self._shell_commands.copy()

    def reset(self) -> "ServiceCommandBuilder":
        """Reset both command arguments and shell commands."""
        super().reset()
        self._shell_commands = []
        return self

    def process(self, target_format: str = "generic") -> "CommandProcessor":
        """Create a CommandProcessor and store the built commands' structure on it.

        The processor does not read the stored structure or format: pass the
        commands to it, as ``process_commands`` does with
        ``process().process_command_list(...)``.

        Args:
            target_format: Stored on the processor; no processing step reads
                it, so every format gives the same output

        Returns:
            A new CommandProcessor
        """
        processor = CommandProcessor()

        # Create a command structure that CommandProcessor expects
        command_structure = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": self._shell_commands,  # Put our commands in pre_run by default
            "run_cmd": {},
            "post_run_cmds": [],
        }

        # Store the command structure and target format for later processing
        processor._pending_structure = command_structure
        processor._target_format = target_format

        return processor

    def process_commands(self, target_format: str = "generic") -> List[Dict[str, Any]]:
        """Process the built commands and return processed command list.

        Convenience method for: builder.process().process_command_list(builder.build_commands())

        Args:
            target_format: Passed to ``process``, which only stores it; the
                output is the same for every format

        Returns:
            List of processed command dictionaries
        """
        processor = self.process(target_format)
        return processor.process_command_list(self._shell_commands)

    def _validate_command_syntax(self, command: str) -> None:
        """Validate shell command syntax and log warnings for common issues.

        This method performs non-breaking validation - it logs warnings but
        does not raise exceptions to maintain backward compatibility.

        Args:
            command: The shell command to validate
        """
        validation_warnings = []

        # Check redirection syntax using existing utility
        if not validate_redirection_syntax(command):
            validation_warnings.append(
                "REDIRECTION ERROR: Malformed redirection syntax detected"
            )

        # Additional specific checks for template generation issues
        self._check_template_generation_issues(command, validation_warnings)

        # Use existing CommandValidator for comprehensive validation
        validation_result = self._validator.validate_command(command)

        if not validation_result.is_valid:
            validation_warnings.extend(validation_result.errors)

        # Add any warnings from the validator
        if validation_result.warnings:
            for warning in validation_result.warnings:
                if warning.startswith(_UNQUOTED_VARIABLES):
                    names = warning[len(_UNQUOTED_VARIABLES) :].split(", ")
                    shown_names = _names_shown(names, command, ", ".join)
                    warning = f"{_UNQUOTED_VARIABLES}{shown_names}"
                validation_warnings.append(warning)

        # The structure check counts brackets as raw characters, so it runs on
        # single-line commands only: multi-line blocks (heredoc wrappers, analysis
        # scripts) hold quoted regex brackets it would misread as unbalanced.
        if "\n" not in command:
            (
                structure_ok,
                structure_error,
            ) = self._validator.validate_command_structure(command)
            if not structure_ok:
                validation_warnings.append(f"STRUCTURE WARNING: {structure_error}")

        # Log all validation issues as warnings (non-breaking)
        if validation_warnings:
            shown = masked_command_text(command)
            # Use print for immediate visibility during testing
            print(
                f"⚠️  SHELL SYNTAX ERROR: {len(validation_warnings)} issue(s) in command:"
            )
            print(f"   Command: {shown}")

            for i, warning in enumerate(validation_warnings, 1):
                print(f"   {i}. {warning}")

            # Add specific fixes for common issues
            if any("redirection" in w.lower() for w in validation_warnings):
                print("   💡 FIX: Change '>N/path' to 'N>/path' (e.g., '2>/dev/null')")

            # Only a quote left open, not an unquoted-variable finding.
            if any(
                "unbalanced" in w.lower() and "quote" in w.lower()
                for w in validation_warnings
            ):
                print(
                    "   💡 FIX: Check for unmatched quotes - ensure all strings are properly quoted"
                )

            if any("dangerous" in w.lower() for w in validation_warnings):
                print(
                    "   💡 WARNING: This command contains potentially dangerous patterns"
                )

            print("   📍 Location: ServiceCommandBuilder.add_command()")

            # Also log through the logger system
            self._logger.warning(
                "Command syntax validation found issues in command: %s",
                shown,
            )
            for warning in validation_warnings:
                self._logger.warning("  - %s", warning)

    def _check_template_generation_issues(
        self, command: str, validation_warnings: list
    ) -> None:
        """Check for specific issues common in template-generated commands."""
        # Check for double eval patterns
        if 'eval "eval' in command or "eval 'eval" in command:
            validation_warnings.append(
                "DOUBLE EVAL ERROR: Command contains nested eval statements"
            )

        # Check for malformed redirections (specific patterns)
        malformed_redirections = re.findall(r">\d+/", command)
        if malformed_redirections:
            names = _names_shown(malformed_redirections, command)
            validation_warnings.append(
                f"REDIRECTION ERROR: Found malformed redirections: {names}"
            )

        # Check for excessive command chaining (potential template concatenation issues)
        semicolon_count = command.count(";")
        if semicolon_count > 5:
            validation_warnings.append(
                f"COMPLEXITY WARNING: Command contains {semicolon_count} semicolons - consider breaking into multiple commands"
            )

        # Check for HEREDOC abuse (HEREDOC for simple commands); a '<<' in quotes
        # and a '<<<' here-string open none
        if len(command.split("\n")) == 1 and any(
            command[:operator].endswith("cat ")
            for operator in read_shell(command).here_documents
        ):
            validation_warnings.append(
                "TEMPLATE ERROR: Using HEREDOC for single-line command - unnecessary complexity"
            )

        # Check for unescaped template variables
        template_vars = re.findall(r"\{\{[^}]+\}\}", command)
        if template_vars:
            names = _names_shown(template_vars, command)
            validation_warnings.append(
                f"TEMPLATE ERROR: Unprocessed template variables: {names}"
            )

        # Check for dangerous eval patterns in templates
        if re.search(r'eval\s+"[^"]*\$[^"]*"', command):
            validation_warnings.append(
                "SECURITY WARNING: eval with variable interpolation detected"
            )

        # Check for overly long single-line commands (template concatenation issue)
        if "\n" not in command and len(command) > 200:
            validation_warnings.append(
                f"READABILITY WARNING: Single-line command is {len(command)} characters - consider using multiline format"
            )
