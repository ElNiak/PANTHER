"""Command Builder Base Class.

Provides a fluent interface for accumulating command arguments, then emitting
them as a list of strings (``build_args``).

Example:
    ::

        builder = CommandBuilder()
        args = builder.reset().add_argument("picoquic_sample").build_args()
        # args == ["picoquic_sample"]
"""

from typing import Dict, List

from panther.core.utils.logging_mixin import LoggerMixin


class CommandBuilder(LoggerMixin):
    """Base class for building commands with common patterns.

    Uses the builder (fluent) pattern so callers can chain ``add_argument``
    calls and finish with ``build_args()``.

    Nothing fills the environment-variable store any more, so ``build_env()``
    always returns an empty dict.

    Subclass ``ServiceCommandBuilder`` accumulates the shell commands of a
    service's command phases.
    """

    def __init__(self):
        """Start with no command arguments and no environment variables."""
        super().__init__()
        self._command_args: List[str] = []
        self._env_vars: Dict[str, str] = {}

    def reset(self) -> "CommandBuilder":
        """Reset the builder to start fresh."""
        self._command_args = []
        self._env_vars = {}
        return self

    def add_argument(self, arg: str) -> "CommandBuilder":
        """Add a single argument."""
        self._command_args.append(str(arg))
        return self

    def build_args(self) -> List[str]:
        """Build and return the command arguments."""
        return self._command_args.copy()

    def build_env(self) -> Dict[str, str]:
        """Build and return the environment variables (always empty)."""
        return self._env_vars.copy()
