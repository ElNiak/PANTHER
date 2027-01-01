"""Logging mixin.

This module provides a reusable logging mixin for classes across PANTHER.
"""

import logging
from typing import Any, Dict, Optional

from .feature_logger_mixin import FeatureLoggerMixin

# Add TRACE level
TRACE = 5
logging.addLevelName(TRACE, "TRACE")


class LoggerMixin(FeatureLoggerMixin):
    """Logging mixin that combines standard logging with feature-aware levels.

    This mixin automatically creates a logger based on the class name
    and provides common logging patterns used throughout PANTHER, now with
    feature-specific logging level support.
    """

    def __init__(self, *args, **kwargs):
        """Initialize the mixin and its feature-aware logger."""
        super().__init__(*args, **kwargs)
        self._logger: Optional[logging.Logger] = None
        self._log_context = {}
        # Initialize feature-aware logging
        self.__init_logger__()

    @property
    def logger(self) -> logging.Logger:
        """Get or create a logger for this class.

        Returns:
            logging.Logger: Logger instance named after the class
        """
        # Use the feature-aware logger from FeatureLoggerMixin
        if not hasattr(self, "_logger") or self._logger is None:
            # Get feature-aware logger from parent mixin (this respects feature_levels)
            feature_logger = super().logger
            self._logger = feature_logger

            # Add trace method if not already present
            if not hasattr(self._logger, "trace"):
                self._logger.trace = lambda msg, *args, **kwargs: self._logger.log(
                    TRACE, msg, *args, **kwargs
                )
        return self._logger

    def log_initialization(self, entity_name: str, additional_info: str = "") -> None:
        """Log initialization of an entity with consistent format.

        Args:
            entity_name: Name of the entity being initialized
            additional_info: Additional information to log
        """
        message = f"Initializing {self.__class__.__name__} for '{entity_name}'"
        if additional_info:
            message += f" - {additional_info}"
        self.logger.debug(message)

    def log_with_context(self, level: int, msg: str, **context: Any) -> None:
        """Log with additional context that can be filtered.

        Args:
            level: Logging level
            msg: Message to log
            **context: Additional context parameters
        """
        if self._should_log_with_context(level, context):
            context_str = " ".join(f"{k}={v}" for k, v in context.items())
            self.logger.log(level, f"{msg} [{context_str}]")

    def _should_log_with_context(self, level: int, context: Dict[str, Any]) -> bool:
        """Determine if message should be logged based on context.

        Args:
            level: Logging level
            context: Context dictionary

        Returns:
            bool: True if message should be logged
        """
        # Skip no-op operations
        if context.get("operation") == "no-op":
            return False

        # Skip empty commands
        command = context.get("command", "")
        if command in [
            "",
            "No commands",
            "No pre-run commands",
            "No post-run commands",
            "No compile commands",
            "No post-compile commands",
        ]:
            return False

        # Always log errors and warnings
        if level >= logging.WARNING:
            return True

        # Apply context-based filtering
        return True

    def log_operation_start(self, operation: str, **kwargs: Any) -> None:
        """Log the start of an operation.

        Args:
            operation: Name of the operation starting
            **kwargs: Additional context to include in the log
        """
        # Filter out verbose kwargs at INFO level
        if self.logger.isEnabledFor(logging.INFO):
            filtered_kwargs = {
                k: v
                for k, v in kwargs.items()
                if k in ["name", "type", "count", "target"]
            }
            context = f" with {filtered_kwargs}" if filtered_kwargs else ""
            self.logger.info(f"Starting {operation}{context}")

        # Log full context at DEBUG level
        if kwargs and self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(f"Full context for {operation}: {kwargs}")

    def log_operation_complete(self, operation: str, **kwargs: Any) -> None:
        """Log the completion of an operation.

        Args:
            operation: Name of the operation completed
            **kwargs: Additional context to include in the log
        """
        # Filter out verbose kwargs at INFO level
        if self.logger.isEnabledFor(logging.INFO):
            filtered_kwargs = {
                k: v
                for k, v in kwargs.items()
                if k in ["name", "duration", "result", "count"]
            }
            context = f" with {filtered_kwargs}" if filtered_kwargs else ""
            self.logger.info(f"Completed {operation}{context}")

        # Log full context at DEBUG level
        if kwargs and self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(f"Full context for completed {operation}: {kwargs}")

    def log_operation_failed(
        self, operation: str, error: Exception, **kwargs: Any
    ) -> None:
        """Log the failure of an operation.

        Args:
            operation: Name of the operation that failed
            error: Exception that caused the failure
            **kwargs: Additional context to include in the log
        """
        context = f" with {kwargs}" if kwargs else ""
        self.logger.error(f"Failed {operation}{context}: {error}", exc_info=True)
