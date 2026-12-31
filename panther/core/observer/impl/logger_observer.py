"""Event-Aware Logger Observer Module.

This module provides an enhanced logger observer that uses event types and context
for intelligent logging with color coding, filtering, and adaptive formatting.
"""

import itertools
import logging
import logging.handlers
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

try:
    import click  # noqa: F401 - the import is the check

    CLICK_AVAILABLE = True
except ImportError:
    CLICK_AVAILABLE = False

from panther.config.core.models.observer import parse_file_size
from panther.core.events.base.event_base import BaseEvent
from panther.core.events.environment.events import (
    EnvironmentErrorEvent,
    EnvironmentEvent,
)
from panther.core.events.event_summarizer import EventImportance, EventSummarizer
from panther.core.events.experiment.events import (
    ExperimentEvent,
    ExperimentFailedEvent,
    ExperimentFinishedEarlyEvent,
)
from panther.core.events.service.events import (
    DockerBuildCompletedEvent,
    DockerBuildFailedEvent,
    DockerBuildStartedEvent,
    ServiceErrorEvent,
)
from panther.core.events.test.events import TestEvent, TestFailedEvent
from panther.core.observer.base.typed_observer_interface import ITypedObserver
from panther.core.observer.impl.event_colors import get_severity_indicator
from panther.core.utils.logger_factory import is_terminal_capable, level_number

# Map event types to colorlog colors for consistent coloring
EVENT_LOG_COLORS = {
    "system": "cyan",
    "test": "blue",
    "network": "magenta",
    "error": "bold_red",
    "fail": "bold_red",
    "warning": "bold_yellow",
    "pass": "bold_green",
    "success": "bold_green",
    "data": "cyan",
    "config": "blue",
    "security": "yellow",
    "performance": "yellow",
    "default": "white",
}

#: Numbers each LoggerObserver's Python logger, so no two observers share one.
_LOGGER_NUMBERS = itertools.count(1)

#: The event classes whose typed handler supplies the summary and the level of
#: their one log line (the summarizer still writes it, in the configured format).
_HANDLER_SUMMARY_EVENTS = frozenset(
    {
        ExperimentFailedEvent,
        TestFailedEvent,
        ServiceErrorEvent,
        EnvironmentErrorEvent,
        DockerBuildStartedEvent,
        DockerBuildCompletedEvent,
        DockerBuildFailedEvent,
    }
)


class _EventLogFileHandler(logging.handlers.RotatingFileHandler):
    """The event log file: created with its folder on the first line written.

    It rotates when ``max_bytes`` and ``backup_count`` are both above zero, and
    is a plain appending file otherwise.
    """

    def __init__(self, filename: str, max_bytes: int, backup_count: int):
        """Open nothing until the first line.

        Args:
            filename: Path of the event log file.
            max_bytes: Size at which the file rotates; 0 never rotates.
            backup_count: Number of rotated files kept; 0 never rotates.
        """
        rotate = max_bytes > 0 and backup_count > 0
        super().__init__(
            filename,
            mode="a",
            maxBytes=max_bytes if rotate else 0,
            backupCount=backup_count if rotate else 0,
            delay=True,
        )

    def _open(self):
        """Create the file's folder, then open the file."""
        Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
        if self.formatter is None:
            from panther.core.utils.logger_factory import LoggerFactory

            self.setFormatter(LoggerFactory._create_file_formatter())
        return super()._open()


class LoggerObserver(ITypedObserver):
    """Enhanced logger observer with event-aware capabilities.

    This observer provides:
    - Color-coded output based on event types (colorlog)
    - Adaptive log formatting based on event context
    - Intelligent filtering and prioritization
    - Multiple output formats (console, file, structured)
    - Event correlation and tracking
    """

    def __init__(
        self,
        log_level: str = "INFO",
        include_data: bool = True,
        excluded_event_types: Optional[List[str]] = None,
        include_event_id: bool = True,
        include_timestamp: bool = False,
        enable_colors: Optional[bool] = None,
        output_file: Optional[str] = None,
        max_data_length: int = 500,
        event_filters: Optional[Dict[str, Callable]] = None,
        correlation_tracking: bool = True,
        structured_output: bool = False,
        global_config: Any = None,
        debug_mode: bool = False,
        track_event_history: bool = False,
        max_history_size: int = 1000,
        log_to_file: bool = True,
        log_to_console: bool = True,
        file_rotation: bool = True,
        max_file_size: Union[int, str] = "10MB",
        backup_count: int = 5,
        importance_threshold: Union[str, EventImportance] = "medium",
    ):
        """Initialize the event-aware logger observer with optional debug capabilities.

        Args:
            log_level: Lowest level of the event lines logged.
            include_data: Add each event's details (`` | key=value``) and its
                TRACE data dump to its lines.
            excluded_event_types: Event type prefixes that are not logged.
            include_event_id: Add the event's id to its line.
            include_timestamp: Start each event line with the event's own time.
            enable_colors: Use colours; detected from the terminal when None.
            output_file: Path of the event log file.
            max_data_length: Longest details text and data dump of a plain-text
                line, in characters, at least 1; a longer one is cut to this
                length, the "..." that marks the cut included.
            event_filters: Per event type, a callable that returns False to drop
                the event.
            correlation_tracking: Group events by their ``correlation_id``.
            structured_output: Log each event as one JSON object.
            global_config: The global configuration; its
                ``progress.enable_progress_bar`` picks the Docker build lines'
                friendly text, and its ``progress.show_docker_events`` false
                drops a successful build's line and a build start's line.
            debug_mode: Log at DEBUG and keep the event history.
            track_event_history: Keep the event history.
            max_history_size: Number of events the history keeps.
            log_to_file: Write the event lines to ``output_file``.
            log_to_console: Print the event lines on the console.
            file_rotation: Rotate ``output_file`` at ``max_file_size``.
            max_file_size: Size at which ``output_file`` rotates: a number of
                bytes, or a number followed by B, KB, MB or GB. Read only when
                ``file_rotation`` is true.
            backup_count: Number of rotated files kept.
            importance_threshold: Lowest event importance that writes a line:
                low, medium, high or critical (in any case), or an
                EventImportance. Every event type the summarizer does not
                classify counts as medium. A line an event's handler logs at
                ERROR or above is written at any threshold.

        Raises:
            ValueError: If ``max_data_length`` is below 1; if
                ``importance_threshold`` names no importance; or if
                ``file_rotation`` is true and ``max_file_size`` is not a size, or
                is a non-zero size under one byte. With ``file_rotation`` false,
                ``max_file_size`` is not read.
        """
        if max_data_length < 1:
            raise ValueError(
                f"max_data_length must be at least 1, got {max_data_length}"
            )
        if isinstance(importance_threshold, EventImportance):
            threshold = importance_threshold
        else:
            # A config's threshold is an enum member or its text
            name = str(getattr(importance_threshold, "value", importance_threshold))
            try:
                threshold = EventImportance[name.upper()]
            except KeyError as error:
                raise ValueError(
                    "importance_threshold must be low, medium, high or critical, "
                    f"got {importance_threshold!r}"
                ) from error
        super().__init__()
        self.importance_threshold = threshold
        self.log_level = level_number(log_level, default=logging.INFO)
        self.include_data = include_data
        self.excluded_event_types = set(excluded_event_types or [])
        self.include_event_id = include_event_id
        self.include_timestamp = include_timestamp
        self.max_data_length = max_data_length
        self.event_filters = event_filters or {}
        self.correlation_tracking = correlation_tracking
        self.structured_output = structured_output
        self.debug_mode = debug_mode
        self.track_event_history = track_event_history or debug_mode
        self.max_history_size = max_history_size

        # Store global config for log formatting settings
        self.config = global_config

        # Auto-detect color capability if not specified
        self.enable_colors = (
            enable_colors if enable_colors is not None else is_terminal_capable()
        )

        # Set up logging using the interface method
        # Use DEBUG level if debug mode is enabled
        if self.debug_mode and self.log_level > logging.DEBUG:
            self.log_level = logging.DEBUG

        max_bytes = parse_file_size(max_file_size) if file_rotation else 0

        # Each observer has its own logger, so its handlers serve it alone
        self.logger = self._setup_logging(
            logger_name=f"DebugObserver-{next(_LOGGER_NUMBERS)}",
            log_level=self.log_level,
            enable_colors=self.enable_colors,
            structured_output=self.structured_output,
        )
        if not log_to_console:
            # A console handler is a stream handler that is not a file handler
            for handler in list(self.logger.handlers):
                if isinstance(handler, logging.StreamHandler) and not isinstance(
                    handler, logging.FileHandler
                ):
                    self.logger.removeHandler(handler)
        if output_file and log_to_file:
            self.logger.addHandler(
                _EventLogFileHandler(output_file, max_bytes, backup_count)
            )

        # Event correlation tracking
        self.event_correlations: Dict[str, List[str]] = {}
        self.event_context: Dict[str, Dict[str, Any]] = {}

        # Statistics tracking
        self.event_counts: Dict[str, int] = {}
        self.error_events: List[Dict[str, Any]] = []

        # Recursion protection
        self._processing_event = False
        self._recursion_depth = 0
        self._max_recursion_depth = 5

        # Set by close(): a closed observer ignores every later event
        self._closed = False

        # Debug mode event history tracking
        if self.track_event_history:
            self.event_history: List[Dict[str, Any]] = []

    def on_event(self, event: BaseEvent) -> bool:
        """Count, track and log one event; a closed observer ignores it.

        Args:
            event: The event.

        Returns:
            False when the observer is closed, or for an experiment finished
            early event's check, which this observer does not confirm; else what
            the event's processing returns.
        """
        if self._closed:
            return False

        # Recursion protection
        if self._recursion_depth >= self._max_recursion_depth:
            # Silently drop the event to prevent infinite recursion
            return False

        self._recursion_depth += 1
        try:
            return self._process_event(event)
        finally:
            self._recursion_depth -= 1

    def _process_event(self, event: BaseEvent) -> bool:
        """Count, track and log one event, writing one line for it.

        The classes in ``_HANDLER_SUMMARY_EVENTS`` go through the typed table to
        their handler, which supplies the summary and level of the event's line;
        every other event gets the summarizer's own line.

        Args:
            event: The event.

        Returns:
            True when the event was handled; False for an experiment finished
            early event's check, or when its typed handler failed.
        """
        event_type = self._get_event_type_safely(event)

        # Skip excluded event types
        if self._should_exclude_event(event_type):
            return True

        if not self._apply_custom_filters(event_type, event):
            return True

        # Special handling for experiment_finished_early check action
        # LoggerObserver should not confirm experiment finished early events
        if (
            isinstance(event, ExperimentFinishedEarlyEvent)
            and getattr(event, "data", {}).get("action") == "check"
        ):
            # Still log the event but don't confirm occurrence
            self._log_event(event)
            return False

        self._update_statistics(event_type, event)

        # Handle correlation tracking
        if self.correlation_tracking:
            self._track_event_correlation(event)

        # Track event history in debug mode
        if self.track_event_history:
            self._track_event_in_history(event, event_type)

        if type(event) in _HANDLER_SUMMARY_EVENTS:
            # The typed table routes it to its handler, which logs its line
            return super().on_event(event)

        # Format and log the event
        self._log_event(event)
        return True

    def _should_exclude_event(self, event_type: str) -> bool:
        """Check if an event should be excluded from logging."""
        return any(
            event_type.startswith(excluded) for excluded in self.excluded_event_types
        )

    def _apply_custom_filters(self, event_type: str, event: BaseEvent) -> bool:
        """Apply custom filters for the event type."""
        if event_type in self.event_filters:
            return self.event_filters[event_type](event)
        return True

    def _update_statistics(self, event_type: str, event: BaseEvent):
        """Update event statistics and tracking."""
        self.event_counts[event_type] = self.event_counts.get(event_type, 0) + 1

        # Track error events
        if "error" in event_type.lower() or "fail" in event_type.lower():
            self.error_events.append(
                {
                    "type": event_type,
                    "timestamp": datetime.now().isoformat(),
                    "data": getattr(event, "data", {}),
                    "id": getattr(event, "id", None),
                }
            )

    def _track_event_correlation(self, event: BaseEvent):
        """Track event correlations and context."""
        event_id = str(getattr(event, "id", "unknown"))
        event_type = self._get_event_type_safely(event)

        # Store event context
        self.event_context[event_id] = {
            "type": event_type,
            "timestamp": getattr(event, "timestamp", datetime.now()),
            "data": getattr(event, "data", {}),
        }

        # Track correlations based on data patterns
        event_data = getattr(event, "data", {})
        if "correlation_id" in event_data:
            corr_id = event_data["correlation_id"]
            if corr_id not in self.event_correlations:
                self.event_correlations[corr_id] = []
            self.event_correlations[corr_id].append(event_id)

    def _is_progress_active(self) -> bool:
        """Check whether the global config turns progress bars on.

        Returns:
            ``progress.enable_progress_bar`` of the global configuration; False
            without a configuration or without Click.
        """
        if not CLICK_AVAILABLE:
            return False
        progress = getattr(getattr(self, "config", None), "progress", None)
        return bool(getattr(progress, "enable_progress_bar", False))

    def _should_use_progress_coordination(self, event: BaseEvent) -> bool:
        """Check whether a Docker build event's line takes its friendly text.

        Args:
            event: The Docker build event.

        Returns:
            True while progress bars are on.
        """
        return self._is_progress_active()

    def _log_event(
        self,
        event: BaseEvent,
        summary: Optional[str] = None,
        level: Optional[int] = None,
    ):
        """Format and log the event's one line, using the EventSummarizer.

        Args:
            event: The event.
            summary: The summary that replaces the summarizer's own, when given.
            level: A typed handler's level for the line, in plain and structured
                output alike; without it the level comes from the event's
                importance (INFO for a structured line). Either way an event
                below the importance threshold (medium by default) is not
                logged, unless this level is ERROR or above.
        """
        event_type = self._get_event_type_safely(event)
        event_id = str(getattr(event, "id", "")) if self.include_event_id else None

        event_data = getattr(event, "data", {}) if hasattr(event, "data") else {}

        # The summarizer reads the experiment's id, the environment's name and
        # the test's name or id from the data, but those events keep them
        # outside it (some test events hold a test_name, which comes first):
        # hand it a copy that holds them. A test's blank id is left out, so the
        # line says 'unknown'
        summary_data = dict(event_data or {})
        if isinstance(event, ExperimentEvent) and event.entity_id:
            summary_data.setdefault("experiment_id", event.entity_id)
        elif isinstance(event, EnvironmentEvent) and event.environment_name:
            summary_data.setdefault("environment_name", event.environment_name)
        elif isinstance(event, TestEvent) and str(event.entity_id or "").strip():
            summary_data.setdefault("test_id", event.entity_id)

        # Use EventSummarizer to process the event
        event_summary = EventSummarizer.summarize_event(event_type, summary_data)
        if summary is not None:
            event_summary.summary = summary

        # A typed handler's line obeys the importance threshold too, so at the
        # default (medium) threshold a LOW event (a build start) writes no line;
        # only a line it logs at ERROR or above, a failure, passes any threshold
        failure_line = level is not None and level >= logging.ERROR
        if not failure_line and not EventSummarizer.should_log_event(
            event_type, self.importance_threshold
        ):
            return

        # Determine log level based on event importance
        log_level = (
            level
            if level is not None
            else self._get_log_level_from_importance(event_summary.importance)
        )

        if self.structured_output:
            self._log_structured_event(
                event,
                event_type,
                event_summary,
                level if level is not None else logging.INFO,
            )
        else:
            # Build a clean, standardized log message
            severity = get_severity_indicator(event_type)
            msg = f"{severity} [{event_type}] {event_summary.summary}"

            if self.include_timestamp:
                event_time = getattr(event, "timestamp", datetime.now())
                msg = f"[{event_time.strftime('%H:%M:%S.%f')[:-3]}] {msg}"

            if event_id:
                msg += f" ({event_id})"

            # Add details for important events
            if (
                self.include_data
                and event_summary.importance.value >= EventImportance.HIGH.value
                and event_summary.details
            ):
                details_str = ", ".join(
                    f"{k}={v}"
                    for k, v in event_summary.details.items()
                    if v is not None
                )
                if details_str:
                    msg += f" | {self._cut_to_max_length(details_str)}"

            # Log at appropriate level
            self.logger.log(log_level, msg)

            # Log full event data at TRACE level
            if (
                self.include_data
                and hasattr(self.logger, "trace")
                and self.logger.isEnabledFor(5)
            ):  # TRACE = 5
                self.logger.trace(
                    f"Full event data for {event_type}: "
                    f"{self._cut_to_max_length(str(event_data))}"
                )

    def _cut_to_max_length(self, text: str) -> str:
        """Cut text to max_data_length characters, an ending "..." included.

        A limit of 3 or less leaves no room for the "...", so the text is only cut.
        """
        if len(text) <= self.max_data_length:
            return text
        if self.max_data_length <= 3:
            return text[: self.max_data_length]
        return text[: self.max_data_length - 3] + "..."

    def _get_log_level_from_importance(self, importance):
        """Convert EventImportance to logging level."""
        mapping = {
            EventImportance.LOW: logging.DEBUG,
            EventImportance.MEDIUM: logging.INFO,
            EventImportance.HIGH: logging.WARNING,
            EventImportance.CRITICAL: logging.ERROR,
        }
        return mapping.get(importance, logging.INFO)

    def _log_structured_event(
        self, event: BaseEvent, event_type: str, event_summary, level: int
    ):
        """Log event in structured JSON format with smart summarization.

        Args:
            event: The event.
            event_type: The event's type string.
            event_summary: The event's summary, its details and importance.
            level: The level the JSON line is logged at.
        """
        import json

        structured_data = {
            "event_type": event_type,
            "importance": event_summary.importance.name,
            "summary": event_summary.summary,
        }
        if self.include_timestamp:
            structured_data["timestamp"] = getattr(
                event, "timestamp", datetime.now()
            ).isoformat()
        structured_data["event_id"] = str(getattr(event, "id", ""))
        if self.include_data:
            structured_data["details"] = event_summary.details

        self.logger.log(level, json.dumps(structured_data, default=str))

    def _log_docker_build_event(self, event: BaseEvent):
        """Log a Docker build event's line, friendly while progress bars are on.

        The friendly text ("Docker build completed", "Docker build failed")
        replaces the summarizer's summary while progress bars are on; otherwise
        the summarizer's own summary stays. Either way the line is written in
        the configured format, a failed build at ERROR and a completed one at
        INFO. With the global configuration's ``progress.show_docker_events``
        false, neither a successful build nor a build start writes a line; a
        failed build is logged at ERROR at any importance threshold. A build
        start keeps the summarizer's summary: it is LOW importance, so at the
        default (medium) importance threshold it writes no line; at a low
        threshold it is logged at INFO.

        Args:
            event: A DockerBuildStartedEvent, DockerBuildCompletedEvent or
                DockerBuildFailedEvent.
        """
        event_data = getattr(event, "data", {})
        failed = isinstance(event, DockerBuildFailedEvent) or (
            isinstance(event, DockerBuildCompletedEvent)
            and not event_data.get("success", False)
        )
        progress = getattr(getattr(self, "config", None), "progress", None)
        if (
            isinstance(event, (DockerBuildStartedEvent, DockerBuildCompletedEvent))
            and not failed
            and not getattr(progress, "show_docker_events", True)
        ):
            return
        level = logging.ERROR if failed else logging.INFO
        friendly = self._should_use_progress_coordination(event)
        if not friendly or isinstance(event, DockerBuildStartedEvent):
            self._log_event(event, level=level)
            return

        service_name = event_data.get("service_name", "Unknown")
        image_name = event_data.get("image_name", "Unknown")
        build_duration = event_data.get("build_duration", 0)
        if isinstance(event, DockerBuildCompletedEvent) and not failed:
            text = f"✅ Docker build completed: {service_name} ({image_name})"
            if build_duration and build_duration > 0:
                text += f" in {build_duration:.1f}s"
        elif isinstance(event, DockerBuildCompletedEvent):
            error_message = event_data.get("error_message", "Unknown error")
            text = (
                f"❌ Docker build failed: {service_name} ({image_name}) "
                f"- {error_message}"
            )
        else:
            error_message = event_data.get("error_message", "Unknown error")
            text = f"❌ Docker build failed: {service_name} - {error_message}"
            if build_duration and build_duration > 0:
                text += f" after {build_duration:.1f}s"
        self._log_event(event, summary=text, level=level)

    def _get_event_type_safely(self, event: BaseEvent) -> str:
        """Safely get the event type from an event object."""
        if hasattr(event, "get_type") and callable(getattr(event, "get_type")):
            return event.get_type()
        elif hasattr(event, "name"):
            return event.name
        else:
            return str(event.__class__.__name__)

    def is_interested(self, event_type: str) -> bool:
        """Check if the observer is interested in an event type."""
        if not event_type:
            return True
        return not self._should_exclude_event(event_type)

    def get_statistics(self) -> Dict[str, Any]:
        """Get logging statistics and insights."""
        return {
            "event_counts": dict(self.event_counts),
            "total_events": sum(self.event_counts.values()),
            "error_events": len(self.error_events),
            "correlation_groups": len(self.event_correlations),
            "unique_event_types": len(self.event_counts),
        }

    def reset_statistics(self):
        """Reset all tracking statistics."""
        self.event_counts.clear()
        self.error_events.clear()
        self.event_correlations.clear()
        self.event_context.clear()

    def close(self) -> None:
        """Close the observer's log handlers and leave its logger silent.

        Every handler on the observer's own logger is removed and closed: the
        event log file's and those ``LoggerFactory.get_logger`` gave it (its
        console handler, and its file handler on the factory's log file). The
        factory's statistics handler, which every logger shares, is removed but
        left open. The logger then holds a ``logging.NullHandler`` and is
        disabled, so a record that still reaches it is neither written nor
        printed by Python's last-resort handler. Every later event is ignored:
        it is neither counted nor tracked. Calling it again does no harm.
        """
        for handler in list(self.logger.handlers):
            self.logger.removeHandler(handler)
            if not getattr(handler, "_panther_shared", False):
                handler.close()
        self.logger.addHandler(logging.NullHandler())
        self.logger.disabled = True
        self._closed = True

    # Typed handlers of the emphasised events: each supplies its line's summary
    # and level, and the summarizer path writes the line in the configured format

    def on_experiment_failed(self, event: ExperimentFailedEvent) -> bool:
        """Log an experiment failure at ERROR, with its error message.

        Args:
            event: The experiment failed event.

        Returns:
            True.
        """
        data = getattr(event, "data", {})
        reason = data.get("error_message") or data.get(
            "failure_reason", "Unknown reason"
        )
        self._log_event(
            event,
            summary=f"🔴 EXPERIMENT FAILED: {event.entity_id or 'unknown'} - {reason}",
            level=logging.ERROR,
        )
        return True

    def on_test_failed(self, event: TestFailedEvent) -> bool:
        """Log a test failure at ERROR, with its reason.

        Args:
            event: The test failed event.

        Returns:
            True.
        """
        test_id = (
            getattr(event, "test_id", None)
            or getattr(event, "entity_id", None)
            or "unknown"
        )
        reason = (
            getattr(event, "failure_reason", None)
            or getattr(event, "data", {}).get("error_message")
            or "Unknown reason"
        )
        self._log_event(
            event, summary=f"❌ TEST FAILED: {test_id} - {reason}", level=logging.ERROR
        )
        return True

    def on_service_error(self, event: ServiceErrorEvent) -> bool:
        """Log a service error at ERROR, with its error message.

        Args:
            event: The service error event.

        Returns:
            True.
        """
        reason = getattr(event, "data", {}).get("error_message") or "Unknown error"
        self._log_event(
            event,
            summary=f"⚠️  SERVICE ERROR: {event.entity_id or 'unknown'} - {reason}",
            level=logging.ERROR,
        )
        return True

    def on_environment_error(self, event: EnvironmentErrorEvent) -> bool:
        """Log an environment error at ERROR, with its error message.

        Args:
            event: The environment error event.

        Returns:
            True.
        """
        reason = getattr(event, "data", {}).get("error_message") or "Unknown error"
        self._log_event(
            event,
            summary=f"🔥 ENVIRONMENT ERROR: {event.entity_id or 'unknown'} - {reason}",
            level=logging.ERROR,
        )
        return True

    def on_docker_build_started(self, event: DockerBuildStartedEvent) -> bool:
        """Hand a Docker build start to the build-event line.

        A build start is LOW importance, so at the default (medium) importance
        threshold it writes no line; at a low threshold it writes the
        summarizer's summary at INFO, unless the global configuration's
        ``progress.show_docker_events`` is false.

        Args:
            event: The Docker build started event.

        Returns:
            True.
        """
        self._log_docker_build_event(event)
        return True

    def on_docker_build_completed(self, event: DockerBuildCompletedEvent) -> bool:
        """Log a Docker build's end at INFO, or at ERROR when it did not succeed.

        With the global configuration's ``progress.show_docker_events`` false,
        a successful build writes no line; a build that did not succeed is
        still logged at ERROR.

        Args:
            event: The Docker build completed event.

        Returns:
            True.
        """
        self._log_docker_build_event(event)
        return True

    def on_docker_build_failed(self, event: DockerBuildFailedEvent) -> bool:
        """Log a failed Docker build at ERROR.

        Args:
            event: The Docker build failed event.

        Returns:
            True.
        """
        self._log_docker_build_event(event)
        return True

    def _track_event_in_history(self, event: BaseEvent, event_type: str):
        """Track event in history for debug mode."""
        if not hasattr(self, "event_history"):
            self.event_history = []

        event_entry = {
            "timestamp": datetime.now(),
            "event_type": event_type,
            "event_id": str(getattr(event, "event_id", "")),
            "event_data": getattr(event, "data", getattr(event, "entity_metadata", {})),
        }

        self.event_history.append(event_entry)

        # Maintain max history size
        if len(self.event_history) > self.max_history_size:
            self.event_history.pop(0)

    def get_event_history(
        self, event_type: Optional[str] = None, limit: Optional[int] = None
    ) -> List[dict]:
        """Get history of events, optionally filtered by type.

        This method provides the same functionality as DebugObserver.

        Args:
            event_type: Optional event type to filter by
            limit: Optional maximum number of events to return

        Returns:
            List of event entries
        """
        if not hasattr(self, "event_history"):
            return []

        if event_type:
            filtered = [e for e in self.event_history if e["event_type"] == event_type]
            return filtered[-limit:] if limit else filtered

        return self.event_history[-limit:] if limit else self.event_history

    def analyze_event_flow(self) -> List[dict]:
        """Analyze event flow for anomalies or bottlenecks.

        This method provides the same functionality as DebugObserver.

        Returns:
            List of analysis results
        """
        if not hasattr(self, "event_history") or len(self.event_history) < 2:
            return []

        analysis = []
        prev_event = self.event_history[0]

        for event in self.event_history[1:]:
            time_diff = (event["timestamp"] - prev_event["timestamp"]).total_seconds()

            # Identify slow transitions (more than 5 seconds)
            if time_diff > 5:
                analysis.append(
                    {
                        "type": "slow_transition",
                        "from_event": prev_event["event_type"],
                        "to_event": event["event_type"],
                        "duration_seconds": time_diff,
                    }
                )

            prev_event = event

        return analysis

    def export_logs(self, output_path: str, format: str = "json") -> bool:
        """Export collected event data to a file.

        Args:
            output_path: Path to write the export file
            format: Export format ('json', 'csv')

        Returns:
            bool: True if export successful, False otherwise
        """
        try:
            if format.lower() == "json":
                self._export_json(output_path)
            elif format.lower() == "csv":
                self._export_csv(output_path)
            else:
                raise ValueError(f"Unsupported export format: {format}")
            return True
        except Exception as e:
            self.logger.error(f"Failed to export logs: {e}")
            return False

    def _export_json(self, output_path: str):
        """Export logs in JSON format."""
        import json

        export_data = {
            "statistics": self.get_statistics(),
            "event_context": {
                k: {**v, "timestamp": v["timestamp"].isoformat()}
                for k, v in self.event_context.items()
            },
            "correlations": self.event_correlations,
            "export_timestamp": datetime.now().isoformat(),
        }

        with open(output_path, "w") as f:
            json.dump(export_data, f, indent=2, default=str)

    def _export_csv(self, output_path: str):
        """Export logs in CSV format."""
        import csv

        with open(output_path, "w", newline="") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(["event_id", "event_type", "timestamp", "data"])

            for event_id, context in self.event_context.items():
                writer.writerow(
                    [
                        event_id,
                        context["type"],
                        context["timestamp"].isoformat(),
                        str(context["data"]),
                    ]
                )
