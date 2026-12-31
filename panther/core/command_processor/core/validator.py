"""Command validation functionality.

Provides ``CommandValidator`` for security and correctness checks on raw
shell command strings, and ``ValidationResult`` for structured error/warning
accumulation.

Checks performed:
    - Dangerous commands (a delete of the whole disk, ``mkfs``, fork bombs,
      etc.) that a shell would run, not their names in a text, a comment or a
      file's name
    - Sensitive commands requiring careful handling (``sudo``, ``chmod``, ...)
    - A single or double quote left open, read the way bash reads quotes,
      escapes, expansions, comments and here-documents
    - A redirection operator that no word follows, such as a '<' at the end
    - Potential injection attempts (excessive separators, backticks) and a
      real ``eval``
    - Risky redirections, such as one that writes to ``/etc/hosts``
    - Unquoted environment variable expansion
    - Syntactic structure (balanced parens, braces, brackets)
"""

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import AbstractSet, FrozenSet, List, Optional, Sequence, Tuple

from panther.core.command_processor.core.dangerous_commands import (
    EVALUATES,
    SYSTEM_FILES,
    find_dangers,
    find_dangers_together,
)
from panther.core.command_processor.core.shell_reader import ShellReading, read_shell

# A command separator, each operator counted once ('||' is one, not three).
_SEPARATOR = re.compile(r"\|\||&&|[|;]")


@lru_cache(maxsize=64)
def _read(command: str) -> Tuple[ShellReading, FrozenSet[str]]:
    """Read a command and find its dangers; the same one is often checked again."""
    reading = read_shell(command)
    return reading, frozenset(find_dangers(command, reading))


@dataclass
class ValidationResult:
    """Accumulator for command validation errors and warnings.

    Attributes:
        is_valid: ``True`` until ``add_error`` is called.
        errors: List of error description strings (validation failures).
        warnings: List of advisory warning strings (non-blocking).
    """

    is_valid: bool
    errors: List[str]
    warnings: List[str]

    def add_error(self, error: str) -> None:
        """Add an error and mark the result as invalid.

        Args:
            error: Human-readable error description.
        """
        self.errors.append(error)
        self.is_valid = False

    def add_warning(self, warning: str) -> None:
        """Add an advisory warning (does not affect ``is_valid``).

        Args:
            warning: Human-readable warning description.
        """
        self.warnings.append(warning)


class CommandValidator:
    """Validate shell commands for security and correctness.

    Performs multi-pass analysis: dangerous commands, sensitive commands,
    a quote left open, a here-string or another redirection without its word,
    injection indicators, redirection safety, and environment variable
    hygiene.  Also offers ``validate_command_structure`` for
    syntactic bracket/brace/parenthesis balance checks.

    Example:
        ::

            validator = CommandValidator()
            result = validator.validate_command("rm -rf /")
            assert not result.is_valid
            assert any("Dangerous" in e for e in result.errors)
    """

    # Dangerous commands that should be avoided
    DANGEROUS_COMMANDS = [
        "rm -rf /",
        "dd if=/dev/zero",
        "mkfs",
        "format",
        ":(){ :|:& };:",  # Fork bomb
    ]

    # Commands that require careful handling
    SENSITIVE_COMMANDS = [
        "sudo",
        "su",
        "chmod",
        "chown",
        "mount",
        "umount",
    ]

    # Shell metacharacters that need escaping
    SHELL_METACHARACTERS = [
        "$",
        "`",
        "\\",
        '"',
        "'",
        "|",
        "&",
        ";",
        "(",
        ")",
        "<",
        ">",
        "{",
        "}",
        "[",
        "]",
        "*",
        "?",
        "~",
        "!",
        "^",
        "#",
    ]

    def validate_command(self, command: str) -> ValidationResult:
        """Validate a shell command for security and correctness.

        Args:
            command: The command to validate

        Returns:
            ValidationResult with validation status
        """
        result = ValidationResult(is_valid=True, errors=[], warnings=[])

        # Check for empty command
        if not command or not command.strip():
            result.add_error("Command is empty")
            return result

        reading, dangers = _read(command)

        self._check_dangerous_commands(dangers, result)

        self._check_sensitive_commands(command, result)

        # Check for a quote left open
        self._check_quotes_balance(reading, result)

        # Check for an operator left without its word
        self._check_missing_word(reading, result)

        self._check_injection_attempts(command, dangers, result)

        # Check for risky redirections
        self._check_redirections(command, dangers, result)

        # Check for environment variable usage
        self._check_environment_variables(command, reading, result)

        return result

    def validate_together(
        self, commands: Sequence[str], run_command: str = ""
    ) -> Tuple[ValidationResult, str]:
        """Validate the accepted commands of one service as one text.

        Args:
            commands: The commands of every phase, in their order.
            run_command: The service's program with its arguments.

        Returns:
            The result, and the first command that names a danger the commands
            run together, empty without one.
        """
        result = ValidationResult(is_valid=True, errors=[], warnings=[])
        dangers = find_dangers_together(commands, run_command)
        self._check_dangerous_commands(dangers.keys(), result)
        self._check_injection_attempts("", dangers.keys(), result)
        self._check_redirections("", dangers.keys(), result)
        return result, next(iter(dangers.values()), "")

    def _check_dangerous_commands(
        self, dangers: AbstractSet[str], result: ValidationResult
    ) -> None:
        """Refuse a dangerous command that a shell would run."""
        for dangerous in self.DANGEROUS_COMMANDS:
            if dangerous in dangers:
                result.add_error(f"Dangerous command pattern detected: {dangerous}")

    def _check_sensitive_commands(self, command: str, result: ValidationResult) -> None:
        """Check for sensitive commands that need careful handling."""
        for sensitive in self.SENSITIVE_COMMANDS:
            if re.search(rf"\b{sensitive}\b", command):
                result.add_warning(f"Sensitive command detected: {sensitive}")

    def _check_quotes_balance(
        self, reading: ShellReading, result: ValidationResult
    ) -> None:
        """Refuse a command that ends inside a single or double quote.

        A quote inside the other kind of quote, an escaped quote, a quote in a
        comment and a quote in a here-document's body are text, as bash reads
        them.
        """
        if reading.open_quote == "'":
            result.add_error("Unbalanced single quotes")
        elif reading.open_quote == '"':
            result.add_error("Unbalanced double quotes")

    def _check_missing_word(
        self, reading: ShellReading, result: ValidationResult
    ) -> None:
        """Refuse a command that leaves a redirection operator without its word.

        Bash refuses such a command before it runs any of it: in 'cat <<<<EOF'
        the '<<<' here-string is followed at once by another redirection, and
        in 'cat < | wc' the '<' has no file.
        """
        if reading.missing_word is not None:
            result.add_error(f"Missing word after '{reading.missing_word}'")

    def _check_injection_attempts(
        self, command: str, dangers: AbstractSet[str], result: ValidationResult
    ) -> None:
        """Check for potential command injection attempts."""
        # Check for multiple command separators, on a single-line command only:
        # a multi-line script separates its own steps.
        if "\n" not in command and len(_SEPARATOR.findall(command)) > 3:
            result.add_warning(
                "Many command separators detected - possible injection attempt"
            )

        # Check for backticks (command substitution)
        if "`" in command:
            result.add_warning(
                "Backticks detected - use $() for command substitution instead"
            )

        # Check for eval usage
        if EVALUATES in dangers:
            result.add_error("Use of 'eval' detected - this is a security risk")

    def _check_redirections(
        self, command: str, dangers: AbstractSet[str], result: ValidationResult
    ) -> None:
        """Check for risky redirections."""
        # Check for redirections to /dev/null without reason
        if "> /dev/null 2>&1" in command:
            result.add_warning("Output is being discarded - ensure this is intentional")

        # Check for overwriting important files
        for file in SYSTEM_FILES:
            if file in dangers:
                result.add_error(f"Attempting to write to system file: {file}")

    def _check_environment_variables(
        self, command: str, reading: ShellReading, result: ValidationResult
    ) -> None:
        """Check for environment variable usage.

        A variable is reported as unquoted only where it stands outside
        quotes, comments and here-document bodies, by its whole name.
        """
        unquoted_vars = reading.variables
        if unquoted_vars:
            result.add_warning(
                f"Unquoted variables detected: {', '.join(unquoted_vars)}"
            )

        # Check for PATH manipulation
        if "PATH=" in command:
            result.add_warning("PATH environment variable is being modified")

    def validate_command_structure(self, command: str) -> Tuple[bool, Optional[str]]:
        """Validate the syntactic structure of a command.

        Args:
            command: The command to validate

        Returns:
            Tuple of (is_valid, error_message)
        """
        # Check for basic syntax errors
        if command.endswith("\\"):
            return False, "Command ends with escape character"

        # Check for unclosed parentheses
        if command.count("(") != command.count(")"):
            return False, "Unbalanced parentheses"

        # Check for unclosed braces
        if command.count("{") != command.count("}"):
            return False, "Unbalanced braces"

        # Check for unclosed brackets
        if command.count("[") != command.count("]"):
            return False, "Unbalanced brackets"

        return True, None
