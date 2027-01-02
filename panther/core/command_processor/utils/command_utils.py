"""Command Generation Utilities.

Provides ``CommandUtils`` -- a collection of static helper methods for
common command generation patterns used across service managers.

Capabilities:
    - Extract working directories from ``cd DIR && CMD`` prefixes.
    - Build an OpenSSL command that generates a self-signed certificate.
    - Log command generation with smart summarization via ``CommandSummarizer``.

Note:
    Uses lazy (function-level) imports for ``ShellCommand`` to avoid circular
    dependencies with the models sub-package.
"""

import logging
import re
import shlex
from typing import TYPE_CHECKING, List, Optional, Tuple

# Import PANTHER's command system
from panther.core.command_processor.utils.summarizer import (
    CommandSummarizer,
    masked_command_text,
)

# Use TYPE_CHECKING to avoid circular imports
if TYPE_CHECKING:
    from panther.core.command_processor.models.shell_command import ShellCommand


class CommandUtils:
    """Static utility methods for common command generation patterns.

    All methods are ``@staticmethod`` so the class acts as a namespace;
    no instance state is required.
    """

    def __init__(self):
        """Initialize CommandUtils with a module-level logger."""
        self.logger = logging.getLogger(__name__)

    @staticmethod
    def extract_working_directory_from_command(
        command: str,
    ) -> Tuple[Optional[str], str]:
        """Extract working directory from commands that start with 'cd' followed by '&&'.

        Args:
            command: Command string to analyze

        Returns:
            tuple: (working_directory, cleaned_command)
                - working_directory: Extracted directory path or None if not found
                - cleaned_command: Command string with cd prefix removed
        """
        command = command.strip()

        # Pattern to match: cd <directory> && <remaining_command>
        cd_pattern = r"^cd\s+([^\s&]+)\s*&&\s*(.+)$"
        match = re.match(cd_pattern, command)

        if match:
            working_dir = match.group(1).strip()
            remaining_command = match.group(2).strip()

            # Remove quotes if present
            if (working_dir.startswith('"') and working_dir.endswith('"')) or (
                working_dir.startswith("'") and working_dir.endswith("'")
            ):
                working_dir = working_dir[1:-1]

            return working_dir, remaining_command

        return None, command

    @staticmethod
    def log_structured_command_generation(
        logger_instance: logging.Logger,
        phase: str,
        commands: List["ShellCommand"],
        level: int = logging.INFO,
    ) -> None:
        """Log structured command generation.

        Args:
            logger_instance: Logger to use
            phase: Generation phase (e.g., 'pre-compile', 'run', 'post-run')
            commands: List of commands to log
            level: Logging level to use
        """
        # Lazy import to avoid circular dependency
        from panther.core.command_processor.models.shell_command import ShellCommand

        command_list = [
            cmd.command if isinstance(cmd, ShellCommand) else str(cmd)
            for cmd in commands
        ]
        if not command_list:
            logger_instance.log(level, "No %s commands generated", phase)
            return
        # Use smart summarization for logging
        CommandUtils.log_command_generation(logger_instance, phase, command_list, level)

    @staticmethod
    def create_certificate_generation_command(
        cert_dir: str,
        cert_name: str = "cert",
        key_name: str = "key",
        common_name: str = "localhost",
        days: int = 365,
    ) -> str:
        """Create an OpenSSL command to generate self-signed certificates.

        Args:
            cert_dir: Directory to store certificates
            cert_name: Certificate file name (without extension)
            key_name: Key file name (without extension)
            common_name: Common name for the certificate
            days: Certificate validity in days

        Returns:
            OpenSSL command string
        """
        cert_path = shlex.quote(f"{cert_dir}/{cert_name}.pem")
        key_path = shlex.quote(f"{cert_dir}/{key_name}.pem")
        safe_subj = shlex.quote(f"/CN={common_name}")

        return (
            f"openssl req -x509 -newkey rsa:4096 -nodes "
            f"-keyout {key_path} -out {cert_path} "
            f"-days {days} -subj {safe_subj}"
        )

    @staticmethod
    def log_command_generation(
        logger_instance: logging.Logger,
        phase: str,
        commands: List[str],
        level: int = logging.INFO,
    ) -> None:
        """Log command generation with smart summarization.

        Args:
            logger_instance: Logger to use
            phase: Generation phase (e.g., 'pre-compile', 'run', 'post-run')
            commands: List of generated commands
            level: Logging level to use
        """
        if not commands:
            logger_instance.log(level, "No %s commands generated", phase)
            return

        # Use smart summarization for logging
        summary = CommandSummarizer.summarize_command_list(commands, max_commands=2)
        stats = CommandSummarizer.get_command_stats(commands)
        patterns = stats.get("top_patterns", [])
        enabled = logger_instance.isEnabledFor(level)
        shown = masked_command_text(patterns) if enabled else ""

        logger_instance.log(
            level,
            "Generated %s commands: %s | %s",
            phase,
            summary,
            shown,
        )
