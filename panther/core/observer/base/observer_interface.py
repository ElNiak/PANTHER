"""Observer Interface Module - Core observer contract for PANTHER.

This module defines the base ``IObserver`` abstract class that all observer
implementations must extend. It provides the foundational contract for event
processing with built-in deduplication protection, interest-based filtering,
and priority-based notification ordering.

Key contracts:
    - ``on_event(event)`` -- abstract, must be implemented by all subclasses
    - ``is_interested(event_type)`` -- override to filter events (default: all)
    - ``get_priority()`` -- override to control notification order (default: 0)

Example:
    Create a custom observer that tracks test events::

        from panther.core.observer.base.observer_interface import IObserver
        from panther.core.events.base.event_base import BaseEvent

        class TestTracker(IObserver):
            def __init__(self):
                super().__init__()
                self.event_count = 0

            def is_interested(self, event_type: str) -> bool:
                return event_type.startswith("test.")

            def on_event(self, event: BaseEvent):
                if event.uuid in self.processed_events_uuids:
                    return  # Skip duplicate
                self.processed_events_uuids.append(event.uuid)
                self.event_count += 1

See Also:
    `panther.core.observer.base.typed_observer_interface.ITypedObserver`
"""

import logging
from abc import ABC, abstractmethod
from typing import List, Optional

from panther.core.events.base.event_base import BaseEvent

# Try to import ColoredFormatter, fallback gracefully if not available
try:
    from colorlog import ColoredFormatter
except ImportError:
    ColoredFormatter = None


class _SharedLockFileHandler(logging.FileHandler):
    """A file handler that uses another handler's lock from the start.

    logging registers a handler for ``logging.shutdown`` while it is being
    built, before the code that builds it has it. A lock given to it only
    afterwards could replace the one a shutdown in another thread holds, and
    that shutdown would then release a lock it does not hold.
    """

    def __init__(self, filename, mode, lock):
        """Open the file, with ``lock`` as the handler's lock.

        Args:
            filename: The log file.
            mode: The mode to open it with.
            lock: The lock to share.

        Raises:
            OSError: When the file cannot be opened.
        """
        self.lock = lock
        super().__init__(filename, mode=mode)

    def createLock(self):
        """Keep the shared lock, where logging would make a new one."""


class IObserver(ABC):
    """Core interface for all observer implementations in PANTHER.

    Defines the contract for event processing with deduplication protection
    and interest-based filtering. All observers must implement ``on_event()``
    and may optionally override ``is_interested()`` and ``get_priority()``.

    Attributes:
        processed_events_uuids: List of UUIDs for events already processed
            by this observer, used for deduplication.

    Example:
        Minimal observer implementation::

            class MinimalObserver(IObserver):
                def on_event(self, event: BaseEvent):
                    if event.uuid in self.processed_events_uuids:
                        return
                    # process event ...
                    self.processed_events_uuids.append(event.uuid)

    See Also:
        `ITypedObserver` for automatic event routing by type.
    """

    def __init__(self):
        """Initialize IObserver."""
        self.processed_events_uuids: List[str] = []

    @abstractmethod
    def on_event(self, event: BaseEvent):
        """Handle an event.

        Args:
            event: The event to handle
        """
        pass

    def is_interested(self, event_type: str) -> bool:
        """Check if this observer is interested in an event type.

        Default implementation is interested in all events.

        Args:
            event_type: Type of event to check interest for

        Returns:
            bool: True if the observer is interested in events of this type
        """
        return True

    def get_priority(self) -> int:
        """Get the priority for this observer.

        Higher values mean higher priority.

        Returns:
            int: Observer priority (default: 0)
        """
        return 0

    def _setup_logging(
        self,
        logger_name: str,
        log_level: int,
        enable_colors: bool = True,
        output_file: Optional[str] = None,
        structured_output: bool = False,
    ):
        """Set up logging for an observer.

        Args:
            logger_name: Name for the logger
            log_level: Logging level (e.g., logging.DEBUG)
            enable_colors: Whether to use colored output; the console's lines
                follow the logger factory's setting, and a log file has none
            output_file: Path to optional log file
            structured_output: Whether to output in structured format

        Returns:
            logging.Logger: Configured logger instance
        """
        # Use LoggerFactory for consistent logging
        from panther.core.utils.logger_factory import LoggerFactory

        logger = LoggerFactory.get_logger(logger_name)

        # If a specific log level is requested, update it
        if log_level != logger.level:
            logger.setLevel(log_level)

        # Store output file path for lazy file handler creation
        # Only create the file when there's actual content to write
        if output_file:
            self._pending_log_file = output_file
            # Add a custom handler that creates file only when needed; keep it
            # and the logger it was added to, so this observer can remove its
            # own handler from a shared logger
            self._log_file_handler = self._add_lazy_file_handler(logger, output_file)
            self._log_file_logger = logger

        return logger

    def _release_log_file_handler(self) -> None:
        """Remove this observer's own log file handler from its logger and close it.

        Observers of one class share a logger, so each one's file handler
        stays on it until it is removed: without this, a later observer's
        lines also reach an earlier observer's log file. Only the handler
        ``_setup_logging`` added for this observer is removed, from the logger
        it was added to (even if ``self.logger`` has been rebound since); the
        logger's other handlers (the console, a shared log file, other
        observers' log files) stay. Calling it again, or on an observer set up
        without a log file, does nothing.
        """
        handler = getattr(self, "_log_file_handler", None)
        if handler is None:
            return
        self._log_file_logger.removeHandler(handler)
        handler.close()
        self._log_file_handler = None
        self._log_file_logger = None

    def _add_lazy_file_handler(self, logger, output_file):
        """Add a lazy file handler that only creates the file on first write.

        Args:
            logger: Logger instance to attach the handler to.
            output_file: Path to the output log file.

        Returns:
            logging.Handler: The handler added to the logger.
        """
        from pathlib import Path

        class LazyFileHandler(logging.Handler):
            """File handler that only creates the file when first log is written."""

            def __init__(self, filepath, mode="a"):
                super().__init__()
                self.filepath = Path(filepath)
                self.mode = mode
                self._file_handler = None

            def emit(self, record):
                # A failure to make the folder, or to open the file (again),
                # goes to handleError as a failed write does, never to the
                # code that logged
                try:
                    # Create the actual file handler only when first log is emitted
                    if self._file_handler is None:
                        # Ensure directory exists
                        self.filepath.parent.mkdir(parents=True, exist_ok=True)
                        # logging.shutdown (interpreter exit, logging.config)
                        # closes the inner handler directly, under that
                        # handler's lock: sharing this one's makes it wait for
                        # a write in progress too
                        self._file_handler = _SharedLockFileHandler(
                            self.filepath, self.mode, self.lock
                        )
                        # Use LoggerFactory's formatter for log files, which
                        # has no colors, for consistency
                        from panther.core.utils.logger_factory import LoggerFactory

                        self._file_handler.setFormatter(
                            LoggerFactory._create_file_formatter()
                        )

                    # Delegate to the actual file handler
                    self._file_handler.emit(record)
                except RecursionError:
                    raise
                except Exception:
                    self.handleError(record)

            def close(self):
                # A write holds this handler's lock (Handler.handle takes it
                # around emit), so closing under it waits for a write in
                # progress instead of closing the stream beneath it. Both
                # closes below also take logging's module lock, inside this
                # one. The inner handler is kept: a later record opens the
                # file again
                self.acquire()
                try:
                    if self._file_handler:
                        self._file_handler.close()
                    super().close()
                finally:
                    self.release()

        # Add the lazy handler to the logger
        lazy_handler = LazyFileHandler(output_file)
        logger.addHandler(lazy_handler)
        return lazy_handler
