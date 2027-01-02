"""Storage Observer Module.

This module provides a storage observer that leverages the ResultsManager
for comprehensive data persistence and retrieval capabilities.
"""

import contextlib
import hashlib
import inspect
import json
import os
import shutil
import tarfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Dict, List, Optional, Set, Tuple

from panther.config.core.models.observer import StorageFormat, StorageObserverConfig
from panther.core.events.base.event_base import BaseEvent
from panther.core.events.environment.events import (
    EnvironmentErrorEvent,
    EnvironmentSetupFailedEvent,
)
from panther.core.events.experiment.events import (
    ExperimentCompletedEvent,
    ExperimentExecutionStartedEvent,
    ExperimentFailedEvent,
    ExperimentFinishedEarlyEvent,
)
from panther.core.events.metrics.events import MetricCollectedEvent, MetricsSummaryEvent
from panther.core.events.service.events import ServiceErrorEvent
from panther.core.events.test.events import (
    TestCompletedEvent,
    TestExecutionStartedEvent,
    TestFailedEvent,
    TestResultEvent,
)
from panther.core.exceptions.fast_fail import ResourceExhaustionException
from panther.core.observer.base.typed_observer_interface import ITypedObserver
from panther.core.observer.management.results_manager import ResultsManager
from panther.plugins.environments.network_environment.link_safe_copy import (
    RefusedPlaceError,
    opener_below,
)


class StorageObserver(ITypedObserver):
    """Storage observer that provides data persistence using ResultsManager.

    Implements singleton pattern per storage path to prevent duplicate event logging.

    This observer handles:
    - Event storage and retrieval
    - Test result aggregation
    - Metrics persistence
    - Data export and import
    - Backups of the files it wrote (backup_data)
    """

    # Class-level registry to maintain one instance per storage path
    _instances = {}
    _instance_lock = None

    def __new__(cls, storage_path: Optional[str] = None, **kwargs):
        """Implement singleton pattern per storage path.

        Returns existing instance if one exists for the same storage path,
        otherwise creates new instance. An existing instance that was closed
        is in use again, so the events it handles leave its log file open.
        An existing instance keeps its own values: each passed argument whose
        value differs from the one it holds is named in a warning on its
        logger. While another construction is still building the instance
        registered for the path, this one waits for it to end; if it failed,
        this one builds a new instance. in_use_when_handed_out says whether the
        instance returned last was in use before: False for a new one and for
        one that was closed. A caller whose next step fails releases only such
        an observer. The default storage path is read from the clock once,
        here, and __init__ uses the path registered.

        Args:
            storage_path: Base path for storage (defaults to outputs/<timestamp>)
            **kwargs: The other constructor arguments; they are bound to
                __init__'s parameters, and max_storage_size, storage_format,
                flush_interval and buffer_size are checked, here

        Returns:
            The observer already registered for the storage path, or a new one

        Raises:
            TypeError: If the arguments do not bind to __init__'s parameters
                (an unknown or misspelt keyword, say).
            ValueError: If max_storage_size is any value
                StorageObserverConfig.max_storage_size refuses (for example a
                bool, a negative number, a fraction, NaN or infinity; a pydantic
                ValidationError), if storage_format is not a StorageFormat
                value, or if flush_interval or buffer_size is any value
                StorageObserverConfig refuses for that setting (for example
                None, 0 or text that is not a whole number; a pydantic
                ValidationError). Each raises before the registry is read or
                written, at a path already in use too.
        """
        # Arguments that do not bind, a refused cap, a refused format and
        # refused flush settings raise before the registry is read or written,
        # so they leave no entry behind and raise at a path already in use too
        arguments = inspect.signature(cls.__init__).bind(None, storage_path, **kwargs)
        arguments.apply_defaults()
        max_storage_size = cls._validated_max_storage_size(
            kwargs.get("max_storage_size")
        )
        storage_format = cls._normalised_storage_format(
            kwargs.get("storage_format", StorageFormat.JSON.value)
        )
        flush_interval, buffer_size = cls._validated_flush_settings(
            arguments.arguments["flush_interval"], arguments.arguments["buffer_size"]
        )
        filters = arguments.arguments["event_type_filters"]
        if filters is None or isinstance(filters, (list, tuple, set, frozenset)):
            filters = set(filters or [])
        readings = {
            "max_storage_size": max_storage_size,
            "storage_format": storage_format,
            "flush_interval": flush_interval,
            "buffer_size": buffer_size,
            "event_type_filters": filters,
        }
        # The passed arguments as an observer holds them, which a reuse
        # compares with the values the observer in use holds
        passed = {
            name: readings.get(name, arguments.arguments[name]) for name in kwargs
        }

        # Initialize lock if not exists
        if cls._instance_lock is None:
            cls._instance_lock = threading.Lock()

        # Normalize storage path for consistent keys
        if storage_path is None:
            timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            storage_path = f"outputs/{timestamp}/storage"

        storage_key = str(Path(storage_path).resolve())

        while True:
            with cls._instance_lock:
                existing_instance = cls._instances.get(storage_key)
                if existing_instance is None:
                    # Create new instance, marked as being built until its
                    # __init__ ends, and with the path __init__ builds
                    instance = super().__new__(cls)
                    instance._construction_done = threading.Event()
                    instance._registered_storage_path = storage_path
                    instance.in_use_when_handed_out = False
                    cls._instances[storage_key] = instance
                    return instance
                construction_done = existing_instance._construction_done
                if construction_done.is_set():
                    existing_instance.in_use_when_handed_out = (
                        not existing_instance._log_closed
                    )
                    # A closed observer is in use again
                    existing_instance._log_closed = False
                    # A low reading ends the run that made it, not a later
                    # one, whose first event is checked again
                    existing_instance._low_disk = None
                    existing_instance.last_disk_check = 0.0
                    break
            # Another construction is still building it: once that ends, the
            # instance is handed out, or, if it failed, a new one is built.
            # The registry lock is not held, as a failed build takes it
            construction_done.wait()

        existing_instance.logger.debug(
            f"Reusing existing StorageObserver instance for path: {storage_path}"
        )
        existing_instance._warn_of_differing_arguments(passed)
        return existing_instance

    def _warn_of_differing_arguments(self, passed: Dict[str, Any]) -> None:
        """Log a warning naming each passed value this observer does not hold.

        Args:
            passed: The arguments a construction at this observer's path
                passed, as the observer would hold them
        """
        differing = [
            f"{name}={value!r} (in use: {getattr(self, name)!r})"
            for name, value in passed.items()
            if getattr(self, name) != value
        ]
        if differing:
            self.logger.warning(
                "StorageObserver for %s is already in use and keeps its values; "
                "the differing arguments are ignored: %s",
                self.storage_path,
                ", ".join(differing),
            )

    @staticmethod
    def _normalised_storage_format(storage_format: Any) -> str:
        """Return the storage format's value, read as StorageObserverConfig reads it.

        Text is read without regard to case, as the config reads it.

        Args:
            storage_format: The format a caller passed to the constructor

        Returns:
            The StorageFormat value ("json" or "csv")

        Raises:
            ValueError: If storage_format is not a StorageFormat value in any
                case.
        """
        if isinstance(storage_format, str) and storage_format.lower() in {
            member.value for member in StorageFormat
        }:
            storage_format = storage_format.lower()
        return StorageFormat(storage_format).value

    @staticmethod
    def _validated_max_storage_size(max_storage_size: Any) -> Optional[int]:
        """Return the cap as StorageObserverConfig reads it.

        Args:
            max_storage_size: The cap a caller passed to the constructor

        Returns:
            None, or the cap as an int of 0 or more

        Raises:
            ValueError: A pydantic ValidationError naming max_storage_size, if
                the value is any value StorageObserverConfig.max_storage_size
                refuses (for example a bool, a negative number, a fraction, NaN
                or infinity).
        """
        return StorageObserverConfig.model_validate(
            {"max_storage_size": max_storage_size}
        ).max_storage_size

    @staticmethod
    def _validated_flush_settings(
        flush_interval: Any, buffer_size: Any
    ) -> Tuple[int, int]:
        """Return flush_interval and buffer_size as StorageObserverConfig reads them.

        Args:
            flush_interval: The interval a caller passed to the constructor
            buffer_size: The held-event cap a caller passed to the constructor

        Returns:
            The interval and the cap, each as an int within the config's range

        Raises:
            ValueError: A pydantic ValidationError naming the setting, if either
                value is any value StorageObserverConfig refuses for it (for
                example None, 0, or text that is not a whole number).
        """
        config = StorageObserverConfig.model_validate(
            {"flush_interval": flush_interval, "buffer_size": buffer_size}
        )
        return config.flush_interval, config.buffer_size

    def _forget_registration(self) -> None:
        """Remove this observer's registry entry, found by identity, if any."""
        with type(self)._instance_lock:
            for key, instance in list(self._instances.items()):
                if instance is self:
                    del self._instances[key]

    def __copy__(self) -> "StorageObserver":
        """Return this observer: a per-path singleton copies to itself."""
        return self

    def __deepcopy__(self, memo: Dict[int, Any]) -> "StorageObserver":
        """Return this observer: a per-path singleton copies to itself.

        Args:
            memo: The deepcopy memo, unused
        """
        return self

    def __init__(
        self,
        storage_path: Optional[str] = None,
        *,
        enable_compression: bool = False,
        max_storage_size: Optional[int] = None,
        auto_backup: bool = True,
        backup_interval: int = 3600,  # 1 hour
        event_type_filters: Optional[List[str]] = None,
        batch_size: int = 100,
        log_level: str = "INFO",
        storage_format: str = "json",
        flush_interval: int = 60,
        buffer_size: int = 1000,
    ):
        """Initialize the storage observer.

        Arguments that do not bind to these parameters, a refused cap, a
        refused storage_format and a refused flush_interval or buffer_size
        raise in __new__, before anything is registered. A construction that
        fails here, such as at a storage path that is an existing file, removes
        the registry entry __new__ made and re-raises; a construction at the
        same path that waited for it then builds a new observer. The arguments
        after storage_path are keyword-only.

        Args:
            storage_path: Base path for storage (defaults to outputs/<timestamp>)
            enable_compression: Whether backup_data writes a .tar.gz archive
                rather than a directory (off by default, as in the config)
            max_storage_size: Bytes the observer's own .jsonl files may reach
                before it stops storing events: an int of 0 or more, or a value
                the config reads as one (numeric text such as "100", 100.0,
                Decimal("100")), kept as that int (0 or None: unlimited)
            auto_backup: Whether the test teardown backs the data up
            backup_interval: Minimum gap in seconds between two backups
            event_type_filters: List of event types to store (None for all)
            batch_size: Number of events to batch before writing
            log_level: Log level of the observer's own logger
            storage_format: Format of the test results file flush_all writes
                ("json" or "csv", in any case, as the config reads it)
            flush_interval: Most seconds pending events wait before an event
                triggers a write to events.jsonl: an int from 1 to 86400, or a
                value the config reads as one, kept as that int
            buffer_size: Most stored events held in memory: once the observer
                holds that many, it writes them to events.jsonl and to their
                category files and frees them. An int from 1 to 100000, or a
                value the config reads as one, kept as that int

        Raises:
            ValueError: If storage_format is not a StorageFormat value in any
                case, if max_storage_size is any value
                StorageObserverConfig.max_storage_size refuses (a pydantic
                ValidationError; for example a bool, a negative number, a
                fraction, NaN or infinity), or if flush_interval or buffer_size
                is any value StorageObserverConfig refuses for that setting (a
                pydantic ValidationError; for example None, 0 or text that is
                not a whole number). Each raises before the observer is
                registered, even at a storage path that already has an
                observer.
        """
        # Skip initialization if this instance is already initialized
        if hasattr(self, "_initialized") and self._initialized:
            return

        # Held for the whole of each event's handling, a flush_all, a
        # statistics read, a backup, an events query, a data export and a
        # release, so two threads never write or free the same held events, and
        # a query or an export never reads a line still being written. Both
        # hold only for writes through this observer's on_event or flush_all: a
        # typed handler (on_test_failed, say) called directly writes without
        # the lock, and an event already on its way when the observer is
        # released is handled under this observer's lock, not under that of a
        # later observer at its path.
        # Re-entrant: flush_all reads the statistics, which query the events,
        # an export runs flush_all, and an event's handling may run flush_all.
        # The lock is not fair and is held across the file reads and writes:
        # any of these calls may wait while other threads keep emitting, and
        # an emitting thread waits for a flush_all's or statistics read's
        # re-read of events.jsonl, a query's read of it, an export, from its
        # flush_all to the write of its file, or a backup's copy or archive of
        # the written files
        self._handling_lock = threading.RLock()

        # A construction that fails leaves no registry entry behind, and no
        # handler on the path's logger that writes its storage_observer.log
        try:
            # Initialize storage path: with none given, the default __new__
            # registered, so the clock is read once
            if storage_path is None:
                storage_path = self._registered_storage_path

            self.storage_path = Path(storage_path)
            self.storage_path.mkdir(parents=True, exist_ok=True)

            self.log_level = log_level

            super().__init__()

            # Create unique logger name based on storage path to prevent
            # cross-contamination: a full digest, so no two paths share it,
            # and no word of the path selects another feature's log level
            storage_key = str(self.storage_path.resolve())
            digest = hashlib.sha256(storage_key.encode()).hexdigest()
            unique_logger_name = f"StorageObserver_{digest}"

            self.logger = self._setup_logging(
                logger_name=unique_logger_name,
                log_level=self.log_level,
                enable_colors=True,
                output_file=self.storage_path / "storage_observer.log",
                structured_output=False,
            )

            # Initialize ResultsManager for core storage functionality
            self.results_manager = ResultsManager(output_dir=str(self.storage_path))
            self.results_manager.register_callback("*", self._log_recorded_result)

            # Configuration
            self.storage_format = self._normalised_storage_format(storage_format)
            self.enable_compression = enable_compression
            self.max_storage_size = self._validated_max_storage_size(max_storage_size)
            self.auto_backup = auto_backup
            self.backup_interval = backup_interval
            self.event_type_filters = set(event_type_filters or [])
            self.batch_size = batch_size
            self.flush_interval, self.buffer_size = self._validated_flush_settings(
                flush_interval, buffer_size
            )

            # Storage tracking
            self.pending_events: List[Dict[str, Any]] = []
            # When events.jsonl was last written (flush_interval counts from it)
            self._last_flush_time = time.time()
            # Every file this observer wrote: what a backup copies, and (its
            # .jsonl files) what the storage cap measures
            self._written_files: Set[Path] = set()
            # The places a WARNING has named whose files are not read
            self._left_out: Set[str] = set()
            self._storage_cap_reached = False
            self._last_backup_time: Optional[float] = None
            # Set by close(), cleared when the path's observer is built again
            self._log_closed = False
            self.storage_stats = {
                "events_stored": 0,
                "events_filtered": 0,
                "storage_size": 0,
                "last_backup": None,
            }

            # Resource monitoring
            self.disk_check_interval = 30  # seconds
            # 0, so the first event is checked: a test can end within the interval
            self.last_disk_check = 0.0
            self.disk_critical_threshold = 0.5  # GB
            # The GB free at the last check that found less than the critical
            # threshold, and that threshold, until take_low_disk_reading hands
            # them over
            self._low_disk: Optional[Tuple[float, float]] = None
            self.resource_monitoring_enabled = True

            self.event_categories = {
                "test_results": [],
                "system_events": [],
                "performance_metrics": [],
                "error_events": [],
                "user_actions": [],
                "network_events": [],
            }
            # Events per category already written to their files that no
            # written statistics file counts yet: those the held-event cap
            # wrote since the last flush_all, and those of a flush_all whose
            # statistics file could not be written
            self._flushed_category_counts: Dict[str, int] = dict.fromkeys(
                self.event_categories, 0
            )
            # The counts of the results exported and cleared by a flush_all
            # whose statistics file could not be written, for the next file
            self._uncounted_results: Dict[str, Dict[Any, Any]] = {
                "by_test": {},
                "by_category": {},
            }

            self.logger.info(
                f"StorageObserver initialized with storage path: {self.storage_path} "
                f"({self.get_instance_count()} storage observers live)"
            )

            # Mark instance as initialized to prevent re-initialization
            self._initialized = True
        except BaseException:
            try:
                if hasattr(self, "logger"):
                    # Each handler writing this path's storage_observer.log is
                    # this construction's own: the registry holds this
                    # instance for the path, a construction at the same path
                    # waits until this one ends, and a release that has
                    # finished removed its own handler. An observer dropped by
                    # clear_instances() keeps its handler, and this removes
                    # it too
                    for handler in self._storage_log_handlers():
                        self.logger.removeHandler(handler)
                        handler.close()
            finally:
                self._forget_registration()
            raise
        finally:
            # A construction at the same path that waits for this one goes on:
            # it hands this observer out, or, once its entry is gone, builds anew
            self._construction_done.set()

    def _log_recorded_result(self, event: TestResultEvent) -> None:
        """Log each result the ResultsManager records, at DEBUG."""
        outcome = "pass" if event.result else "fail"
        self.logger.debug(f"Result recorded: {event.test_name} -> {outcome}")

    def on_event(self, event: BaseEvent) -> bool:
        """Handle generic events and route to typed handlers.

        This method handles special cases like the experiment finished early check,
        then delegates to the parent class for typed event routing. A failed
        disk space check does not drop the event: the event is handled first
        and the check's error is raised after it. When handling the event
        raises instead, that exception propagates and the check's error is
        logged at ERROR, so neither is lost. While the observer is
        closed, its storage_observer.log is closed again once the event is
        handled, so an event that arrives after close() (a test's failed event
        after its teardown, say) is logged and leaves the file closed. Events
        are handled one at a time: a thread that sends one while another is
        being handled waits for it, so no held event is written twice or lost.
        Such a thread also waits for a flush_all, a statistics read, a backup,
        an events query, a data export or a release in progress.

        Raises:
            ResourceExhaustionException: If the periodic disk space check finds
                less free space than ``disk_critical_threshold``; raised after
                the event is handled.
        """
        with self._handling_lock:
            try:
                # Check disk space periodically when handling events. The event
                # manager catches and logs the error, so the event is handled
                # before it is raised, and the error stops nothing by itself:
                # the experiment manager asks for the reading after each test
                # (take_low_disk_reading) and may end the run on it
                disk_error = None
                try:
                    self._check_disk_space()
                except ResourceExhaustionException as error:
                    disk_error = error

                handled_without_raising = False
                try:
                    # Special handling for experiment finished early check action
                    check_request = (
                        isinstance(event, ExperimentFinishedEarlyEvent)
                        and getattr(event, "data", {}).get("action") == "check"
                    )
                    if check_request:
                        self.logger.debug(
                            "Check request for ExperimentFinishedEarlyEvent - "
                            "returning False as StorageObserver doesn't track "
                            "this state"
                        )
                        handled = False
                    else:
                        # Call parent to handle typed event routing
                        handled = super().on_event(event)
                    self._flush_if_due()
                    handled_without_raising = True
                    return handled
                finally:
                    # The check already counted for this interval, so its error
                    # is raised or logged here, never dropped. Raising it while
                    # the handling's own exception propagates would replace
                    # that one (a KeyboardInterrupt too), so then it is logged
                    # instead
                    if disk_error is not None:
                        try:
                            if handled_without_raising:
                                raise disk_error
                            self.logger.error(
                                "Disk space check failed: %s; handling the event "
                                "then raised too",
                                disk_error,
                            )
                        finally:
                            # The raised error's traceback holds this frame, so
                            # the frame must not hold the error
                            disk_error = None
            finally:
                if getattr(self, "_log_closed", False):
                    # A failed re-close must not replace the event's own outcome
                    with contextlib.suppress(OSError):
                        self._close_log_handles()

    # Typed event handlers

    def on_test_execution_started(self, event: TestExecutionStartedEvent) -> bool:
        """Handle test started event."""
        self._store_test_event(event, "test.started")
        return True

    def on_test_completed(self, event: TestCompletedEvent) -> bool:
        """Handle test completed event."""
        # Create a TestResultEvent for ResultsManager
        test_result_event = TestResultEvent(
            name="test.completed",
            test_name=event.test_name,
            result=True,
            data={
                "test_id": event.test_id,
                "duration": (event.data or {}).get("total_duration_seconds"),
            },
            metadata={"original_event_id": str(getattr(event, "event_id", event.id))},
        )
        self.results_manager.on_event(test_result_event)
        self._store_test_event(event, "test.completed")
        # Flush after each test to ensure data is persisted
        try:
            self._flush_pending_events()
        except Exception as e:  # pylint: disable=broad-exception-caught
            self.logger.warning("Failed to flush events after test completed: %s", e)
        return True

    def on_test_failed(self, event: TestFailedEvent) -> bool:
        """Handle test failed event."""
        # Create a TestResultEvent for ResultsManager
        test_result_event = TestResultEvent(
            name="test.failed",
            test_name=getattr(
                event, "test_name", getattr(event, "entity_id", "unknown")
            ),
            result=False,
            data={
                "test_id": getattr(
                    event, "test_id", getattr(event, "entity_id", "unknown")
                ),
                "failure_reason": getattr(event, "failure_reason", None)
                or getattr(event, "data", {}).get("error_message", "Unknown"),
            },
            metadata={"original_event_id": str(getattr(event, "event_id", event.id))},
        )
        self.results_manager.on_event(test_result_event)
        self._store_error_event(event, "test.failed")
        # Flush after each test failure to ensure error data is persisted
        try:
            self._flush_pending_events()
        except Exception as e:  # pylint: disable=broad-exception-caught
            self.logger.warning("Failed to flush events after test failed: %s", e)
        return True

    def on_experiment_execution_started(
        self, event: ExperimentExecutionStartedEvent
    ) -> bool:
        """Handle experiment started event."""
        self._store_system_event(event, "experiment.started")
        return True

    def on_experiment_completed(self, event: ExperimentCompletedEvent) -> bool:
        """Handle experiment completed event."""
        self._store_system_event(event, "experiment.completed")
        # Flush all pending data when experiment completes
        self.flush_all()
        return True

    def on_experiment_failed(self, event: ExperimentFailedEvent) -> bool:
        """Handle experiment failed event."""
        self._store_error_event(event, "experiment.failed")
        # Flush all pending data when experiment fails
        self.flush_all()
        return True

    def on_service_error(self, event: ServiceErrorEvent) -> bool:
        """Handle service error event."""
        self._store_error_event(event, "service.error")
        return True

    def on_environment_error(self, event: EnvironmentErrorEvent) -> bool:
        """Handle environment error event."""
        self._store_error_event(event, "environment.error")
        return True

    def on_environment_setup_failed(self, event: EnvironmentSetupFailedEvent) -> bool:
        """Store the failed set-up of an environment as an error event.

        The test's own ``test.environment_setup_failed`` tells the same failure
        and is not stored.

        Args:
            event: The failed set-up.

        Returns:
            bool: True, as the event is handled.
        """
        self._store_error_event(event, "environment.setup_failed")
        return True

    def on_metrics_summary(self, event: MetricsSummaryEvent) -> bool:
        """Handle metrics summary event."""
        self._store_performance_event(event, "metrics.summary")
        return True

    def on_metric_collected(self, event: MetricCollectedEvent) -> bool:
        """Handle custom metric collected event."""
        self._store_performance_event(event, "metric.collected")
        return True

    def on_unknown_event(self, event: BaseEvent) -> bool:
        """Handle unknown events."""
        event_type = self._get_event_type_safely(event)

        # Apply event type filters if configured
        if self.event_type_filters and not self._should_store_event(event_type):
            self.storage_stats["events_filtered"] += 1
            return True

        # Store as generic event
        self._categorize_and_store_event(event, event_type)

        # Handle batched storage
        if len(self.pending_events) >= self.batch_size:
            self._flush_pending_events()

        return True

    def _should_store_event(self, event_type: str) -> bool:
        """Check if an event type should be stored."""
        if not self.event_type_filters:
            return True

        return any(
            event_type.startswith(filter_type)
            for filter_type in self.event_type_filters
        )

    def _categorize_and_store_event(self, event: BaseEvent, event_type: str):
        """Categorize an event and store it in the appropriate category."""
        # Convert event to storage format
        event_data = self._convert_event_to_dict(event, event_type)

        # Add to pending events
        self.pending_events.append(event_data)

        # Categorize for specialized handling
        category = self._determine_event_category(event_type)
        self.event_categories[category].append(event_data)

        # Handle special event types
        if event_type.startswith("test."):
            self._handle_test_event(event, event_type)
        elif event_type.startswith("performance."):
            self._handle_performance_event(event, event_type)
        elif "error" in event_type.lower() or "fail" in event_type.lower():
            self._handle_error_event(event, event_type)

        self._limit_held_events()

    def _convert_event_to_dict(
        self, event: BaseEvent, event_type: str
    ) -> Dict[str, Any]:
        """Convert an event to a dictionary for storage."""
        return {
            "id": str(getattr(event, "id", "")),
            "type": event_type,
            "timestamp": getattr(event, "timestamp", datetime.now()).isoformat(),
            "data": getattr(event, "data", getattr(event, "entity_metadata", {})),
            "metadata": {
                "class": event.__class__.__name__,
                "storage_timestamp": datetime.now().isoformat(),
            },
        }

    def _determine_event_category(self, event_type: str) -> str:
        """Determine the storage category for an event type."""
        if event_type.startswith("test."):
            return "test_results"
        elif event_type.startswith("performance."):
            return "performance_metrics"
        elif "error" in event_type.lower() or "fail" in event_type.lower():
            return "error_events"
        elif event_type.startswith("user."):
            return "user_actions"
        elif event_type.startswith("network."):
            return "network_events"
        else:
            return "system_events"

    def _store_test_event(self, event: BaseEvent, event_type: str):
        """Store test-related event."""
        event_data = {
            "event_id": str(getattr(event, "event_id", event.id)),
            "event_type": event_type,
            "timestamp": event.timestamp.isoformat(),
            "test_id": getattr(event, "test_id", getattr(event, "entity_id", None)),
            "test_name": getattr(event, "test_name", None),
            "data": getattr(event, "data", getattr(event, "entity_metadata", {})),
        }
        self.pending_events.append(event_data)
        self.event_categories["test_results"].append(event_data)
        self._limit_held_events()

    def _store_system_event(self, event: BaseEvent, event_type: str):
        """Store system-related event."""
        event_data = {
            "event_id": str(getattr(event, "event_id", event.id)),
            "event_type": event_type,
            "timestamp": event.timestamp.isoformat(),
            "data": getattr(event, "data", getattr(event, "entity_metadata", {})),
        }
        self.pending_events.append(event_data)
        self.event_categories["system_events"].append(event_data)
        self._limit_held_events()

    def _store_error_event(self, event: BaseEvent, event_type: str):
        """Store error-related event."""
        error_details = getattr(event, "data", None)
        if not isinstance(error_details, dict):
            error_details = {}

        # Extract error message from event data or direct attribute
        error_message = error_details.get("error_message", "")
        if not error_message:
            error_message = getattr(event, "error_message", "")

        event_data = {
            "event_id": str(getattr(event, "event_id", event.id)),
            "event_type": event_type,
            "timestamp": event.timestamp.isoformat(),
            "severity": self._determine_error_severity(event_type, error_details),
            "error_message": error_message,
            "data": getattr(event, "data", getattr(event, "entity_metadata", {})),
        }

        # Write to error log immediately
        error_file = self.storage_path / "error_events.jsonl"
        self._append_to_file(error_file, event_data)

        self.pending_events.append(event_data)
        self.event_categories["error_events"].append(event_data)
        self._limit_held_events()

    def _store_performance_event(self, event: BaseEvent, event_type: str):
        """Store performance-related event."""
        event_data = {
            "event_id": str(getattr(event, "event_id", event.id)),
            "event_type": event_type,
            "timestamp": event.timestamp.isoformat(),
            "metrics": getattr(event, "metrics", {}),
            "data": getattr(event, "data", getattr(event, "entity_metadata", {})),
        }

        # Write to performance log
        perf_file = self.storage_path / "performance_metrics.jsonl"
        self._append_to_file(perf_file, event_data)

        self.pending_events.append(event_data)
        self.event_categories["performance_metrics"].append(event_data)
        self._limit_held_events()

    def _handle_test_event(self, event: BaseEvent, event_type: str):
        """Handle test-specific events using ResultsManager."""
        event_data = getattr(event, "data", {})

        # Create a TestResultEvent for the ResultsManager
        if "test_name" in event_data and "result" in event_data:
            test_result_event = TestResultEvent(
                name=event_type,
                test_name=event_data["test_name"],
                result=event_data["result"],
                data=event_data,
                metadata={"original_event_id": str(getattr(event, "id", ""))},
            )

            # Store using ResultsManager
            self.results_manager.on_event(test_result_event)

    def _handle_performance_event(self, event: BaseEvent, event_type: str):
        """Handle performance metrics events."""
        event_data = getattr(event, "data", {})

        # Store performance metrics in specialized format
        perf_data = {
            "event_id": str(getattr(event, "id", "")),
            "metric_type": event_type,
            "timestamp": getattr(event, "timestamp", datetime.now()).isoformat(),
            "values": event_data,
        }

        perf_file = self.storage_path / "performance_metrics.jsonl"
        self._append_to_file(perf_file, perf_data)

    def _handle_error_event(self, event: BaseEvent, event_type: str):
        """Handle error events with special attention."""
        event_data = getattr(event, "data", {})

        # Store error events in dedicated error log
        error_data = {
            "event_id": str(getattr(event, "id", "")),
            "error_type": event_type,
            "timestamp": getattr(event, "timestamp", datetime.now()).isoformat(),
            "severity": self._determine_error_severity(event_type, event_data),
            "details": event_data,
        }

        error_file = self.storage_path / "error_events.jsonl"
        self._append_to_file(error_file, error_data)

    def _determine_error_severity(
        self, event_type: str, event_data: Dict[str, Any]
    ) -> str:
        """Determine the severity level of an error event.

        The event's own ``error_type`` decides first, when it is set and names
        a severity; the event type decides otherwise.
        """
        error_type = (
            event_data.get("error_type") if isinstance(event_data, dict) else None
        )
        if error_type is not None:
            severity = self._severity_named_in(str(error_type))
            if severity is not None:
                return severity
        return self._severity_named_in(event_type) or "info"

    @staticmethod
    def _severity_named_in(text: str) -> Optional[str]:
        """Return the severity a type name implies, or None if it names none."""
        lowered = text.lower()
        if "critical" in lowered:
            return "critical"
        elif "error" in lowered:
            return "error"
        elif "warning" in lowered:
            return "warning"
        elif "fail" in lowered:
            return "error"
        return None

    def _flush_pending_events(self):
        """Flush pending events to storage."""
        if not self.pending_events:
            return

        # Store events in main event log
        events_file = self.storage_path / "events.jsonl"

        for event_data in self.pending_events:
            if self._append_to_file(events_file, event_data):
                self.storage_stats["events_stored"] += 1

        self.pending_events.clear()
        self._last_flush_time = time.time()

        self._update_storage_size()

    def _flush_if_due(self) -> None:
        """Write the pending events once flush_interval seconds have passed.

        The interval counts from the last write to events.jsonl; it is checked
        as each event is handled, so no thread is involved.
        """
        if (
            self.pending_events
            and time.time() - self._last_flush_time >= self.flush_interval
        ):
            self._flush_pending_events()

    def _write_held_categories(self) -> Dict[str, int]:
        """Write the held events to their category files, then free them.

        The store path already wrote each error event and performance record to
        its file, so those two are not written again.

        Returns:
            Dict[str, int]: The number of events freed, per category.
        """
        written = {}
        for category, events in self.event_categories.items():
            written[category] = len(events)
            if events:
                if category not in ("error_events", "performance_metrics"):
                    category_file = self.storage_path / f"{category}.jsonl"
                    for event_data in events:
                        self._append_to_file(category_file, event_data)
                events.clear()
        return written

    def _limit_held_events(self) -> None:
        """Write and free the held events once buffer_size of them are held.

        The pending events are written to events.jsonl first: they share their
        event dicts with the categories, so freeing only the categories would
        free nothing. The written counts are kept, so the statistics still
        count every event stored since the last statistics file was written.
        """
        held = sum(len(events) for events in self.event_categories.values())
        if held < self.buffer_size:
            return
        self._flush_pending_events()
        for category, count in self._write_held_categories().items():
            self._flushed_category_counts[category] += count

    def _append_to_file(self, file_path: Path, data: Dict[str, Any]) -> bool:
        """Append data to a JSONL file, unless the storage cap is reached.

        Returns:
            bool: True if the line was written, False otherwise
        """
        try:
            if self._storage_is_full():
                return False
            with open(file_path, "a") as f:
                f.write(json.dumps(data, default=str) + "\n")
            self._written_files.add(file_path)
            return True
        except Exception as e:
            self.logger.error(f"Failed to write to {file_path}: {e}")
            return False

    def _own_events_size(self) -> int:
        """Return the bytes in the .jsonl files this observer wrote."""
        return sum(
            path.stat().st_size
            for path in self._written_files
            if path.suffix == ".jsonl" and path.is_file()
        )

    def _storage_is_full(self) -> bool:
        """Tell whether max_storage_size is reached, warning once when it is."""
        if self._storage_cap_reached:
            return True
        if not self.max_storage_size:
            return False
        size = self._own_events_size()
        if size < self.max_storage_size:
            return False
        self._storage_cap_reached = True
        self.logger.warning(
            f"Storage cap reached in {self.storage_path}: its event files hold "
            f"{size} bytes (max_storage_size {self.max_storage_size}); "
            "no further events are stored"
        )
        return True

    def _update_storage_size(self):
        """Update storage size statistics from the observer's own .jsonl files."""
        try:
            self.storage_stats["storage_size"] = self._own_events_size()
        except Exception as e:
            self.logger.error(f"Failed to calculate storage size: {e}")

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
        return self._should_store_event(event_type)

    def get_priority(self) -> int:
        """Get the priority for this observer."""
        return 50  # Medium priority - storage should happen after processing

    def flush_all(self):
        """Flush all pending data, then write the test results and statistics.

        The results land in ``test_results_<timestamp>.<storage_format>`` and
        the statistics in ``storage_statistics.json``, both under the storage
        path. The recorded results are then cleared, so a later flush does not
        export them again. A second flush in the same second does not write
        over the first one's export: its own takes the next free name
        (``test_results_<timestamp>_2.<storage_format>``, and so on). A second
        flush with no new result writes an export holding no results (in csv
        format, no file) and statistics whose result counts are empty.

        When the statistics file cannot be written, the one an earlier flush
        wrote stays whole and the write's error is raised. The results this flush
        exported are cleared all the same, and the next statistics file counts
        them and this flush's events with its own. When the export failed too,
        the results stay recorded for the next flush.

        Raises:
            Exception: The error of a failed write of the statistics file, an
                OSError among them.
        """
        with self._handling_lock:
            self._flush_pending_events()

            # The statistics count the events written since the last statistics
            # file: the ones this flush writes, the ones the held-event cap
            # wrote and the ones of a flush whose statistics file failed. The
            # counts start again only once the file is written
            for category, count in self._write_held_categories().items():
                self._flushed_category_counts[category] += count

            # One hold of the aggregator's re-entrant lock from the export to
            # the clear, so a result recorded meanwhile waits for the next
            # flush instead of being cleared unexported
            with self.results_manager.aggregator.lock:
                # Trigger ResultsManager export
                export_path = self.results_manager.export_results(self.storage_format)
                if export_path:
                    self._written_files.add(Path(export_path))

                statistics = self.get_storage_statistics()
                try:
                    self._write_statistics_file(statistics)
                except BaseException:
                    # The exported results are in a file, so the next flush must
                    # not export them again, only count them. These counts hold
                    # those of earlier failed flushes too
                    if export_path:
                        self._uncounted_results = statistics["results_manager_stats"]
                        self.results_manager.clear_results()
                    raise

                self._flushed_category_counts = dict.fromkeys(self.event_categories, 0)
                self._uncounted_results = {"by_test": {}, "by_category": {}}
                self.results_manager.clear_results()

            self.logger.info("All storage data flushed")

    def _write_statistics_file(self, statistics: Dict[str, Any]) -> None:
        """Write storage_statistics.json whole, or leave the earlier one as it is.

        The statistics go to a file beside it, which then takes its name, and
        which is removed when the write or the rename fails. Each write has a
        side file of its own, so two observers can write into one folder at
        once: the last to finish leaves its file.

        Args:
            statistics: The statistics to write

        Raises:
            Exception: The error of a failed write or rename, an OSError among
                them.
        """
        statistics_file = self.storage_path / "storage_statistics.json"
        side_file = (
            self.storage_path / f".storage_statistics.json.{uuid.uuid4().hex}.tmp"
        )
        try:
            with open(side_file, "w") as f:
                json.dump(statistics, f, indent=2, default=str)
            os.replace(side_file, statistics_file)
        except BaseException:
            # A failed removal must not replace the write's own error
            with contextlib.suppress(OSError):
                side_file.unlink()
            raise
        self._written_files.add(statistics_file)

    def get_storage_statistics(self) -> Dict[str, Any]:
        """Get storage statistics and information.

        Returns:
            Dict[str, Any]: The storage counters, the stored events counted by
            type, and the recorded results counted by test and by category,
            both counts read at one moment. The events and results of a
            flush_all whose statistics file could not be written are counted
            too, until a statistics file is written. Of the counters,
            events_stored counts the events this observer has written to
            events.jsonl since it was built, so a pending event is not in it
            yet.
        """
        with self._handling_lock:
            self._update_storage_size()
            aggregator = self.results_manager.aggregator
            # One hold of the aggregator's re-entrant lock across the three
            # reads, so a result recorded meanwhile is in both counts or in
            # neither
            with aggregator.lock:
                category_stats = self.results_manager.get_category_stats()
                results_per_test = {
                    test_name: len(aggregator.get_results_by_test(test_name))
                    for test_name in self.results_manager.get_summary()["tests"]
                }
            results_per_category = {
                category: dict(counts) for category, counts in category_stats.items()
            }

            for test_name, count in self._uncounted_results["by_test"].items():
                results_per_test[test_name] = results_per_test.get(test_name, 0) + count
            for category, counts in self._uncounted_results["by_category"].items():
                totals = results_per_category.setdefault(category, {})
                for outcome, count in counts.items():
                    totals[outcome] = totals.get(outcome, 0) + count

            return {
                **self.storage_stats,
                "storage_path": str(self.storage_path),
                "pending_events": len(self.pending_events),
                "category_counts": {
                    category: self._flushed_category_counts[category] + len(events)
                    for category, events in self.event_categories.items()
                },
                "events_by_type": self._count_stored_events_by_type(),
                "results_manager_stats": {
                    "by_test": results_per_test,
                    "by_category": results_per_category,
                },
            }

    def _count_stored_events_by_type(self) -> Dict[str, int]:
        """Count the events stored in events.jsonl by their type."""
        counts: Dict[str, int] = {}
        for event_data in self.query_events():
            event_type = self._stored_event_type(event_data) or "unknown"
            counts[event_type] = counts.get(event_type, 0) + 1
        return counts

    @staticmethod
    def _stored_event_type(event_data: Dict[str, Any]) -> str:
        """Return a stored event's type, under 'type' or 'event_type'."""
        return event_data.get("type") or event_data.get("event_type") or ""

    def _warn_of_left_out(
        self,
        what_is_there: str,
        what_follows: str = "it is not read, and counts as missing",
    ) -> None:
        """Name a place whose file is not read in a WARNING, unless one did before.

        Args:
            what_is_there: The place's path and what stands there.
            what_follows: How the message ends.
        """
        if what_is_there not in self._left_out:
            self._left_out.add(what_is_there)
            self.logger.warning(f"{what_is_there}: {what_follows}")

    def _open_stored(self, path: Path, mode: str = "r") -> Optional[IO]:
        """Open a file of the storage path for reading, through no link there.

        A test's container can write in its storage path.

        Args:
            path: The file, below the storage path.
            mode: As for ``open``.

        Returns:
            The open file, or None when it is missing or when a link or a named pipe
            stands in its place. A WARNING then names the place, once for all the
            readings of this observer.

        Raises:
            OSError: When the file cannot be opened.
        """
        try:
            return open(path, mode, opener=opener_below(self.storage_path))
        except (FileNotFoundError, NotADirectoryError):
            return None
        except RefusedPlaceError as e:
            self._warn_of_left_out(e.reason)
            return None

    def _open_written(self, path: Path) -> Optional[IO[bytes]]:
        """Open a file that this observer wrote, for the backup.

        Args:
            path: The file, below the storage path.

        Returns:
            The open file, or None when no plain file stands in its place any more,
            which a WARNING then names.

        Raises:
            OSError: When the file cannot be opened.
        """
        try:
            stored = self._open_stored(path, "rb")
        except IsADirectoryError:
            self._warn_of_left_out(f"{path} is a folder", "the backup leaves it out")
            return None
        if stored is None and not os.path.lexists(path):
            self._warn_of_left_out(f"{path} is missing", "the backup leaves it out")
        return stored

    def backup_data(self, backup_path: Optional[str] = None) -> bool:
        """Back up the files this observer wrote.

        Copies the observer's own .jsonl files, its results export and its
        statistics file into ``backup_<timestamp>/`` under the storage path,
        or into ``backup_<timestamp>.tar.gz`` there when enable_compression is
        on. A backup is made at most once per backup_interval seconds. It does
        not flush: call flush_all first. A written file that is missing now, or in
        whose place a link or anything else than a plain file stands, is left out,
        and a WARNING names it.

        Args:
            backup_path: Path of the backup, without the ``.tar.gz`` suffix
                (defaults to ``backup_<timestamp>`` under the storage path)

        Returns:
            bool: True if a backup was written, False otherwise, also when none of
            the files could be stored: no backup is made then
        """
        with self._handling_lock, contextlib.ExitStack() as opened:
            try:
                now = time.time()
                if (
                    self._last_backup_time is not None
                    and now - self._last_backup_time < self.backup_interval
                ):
                    self.logger.debug(
                        f"Backup skipped: the last one is less than "
                        f"{self.backup_interval} s old"
                    )
                    return False

                # All are opened first, so that no empty backup is made
                files = [
                    (path.name, opened.enter_context(stored))
                    for path in sorted(self._written_files)
                    if (stored := self._open_written(path)) is not None
                ]
                if not files:
                    self.logger.debug(
                        "Backup skipped: no file that this observer wrote is there"
                    )
                    return False

                if backup_path is None:
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    backup_path = str(self.storage_path / f"backup_{timestamp}")
                backup_dir = Path(backup_path)

                if self.enable_compression:
                    target = backup_dir.with_name(f"{backup_dir.name}.tar.gz")
                    with tarfile.open(target, "w:gz") as archive:
                        for name, stored in files:
                            entry = archive.gettarinfo(
                                arcname=f"{backup_dir.name}/{name}", fileobj=stored
                            )
                            archive.addfile(entry, stored)
                else:
                    target = backup_dir
                    target.mkdir(parents=True, exist_ok=True)
                    for name, stored in files:
                        with open(target / name, "wb") as copy:
                            shutil.copyfileobj(stored, copy)
                        # Of the file that was read: its path can lead elsewhere now
                        shutil.copystat(stored.fileno(), target / name)

                self._last_backup_time = now
                self.storage_stats["last_backup"] = datetime.now().isoformat()
                self.logger.info(f"Data backup created at: {target}")
                return True

            except Exception as e:
                self.logger.error(f"Failed to create backup: {e}")
                return False

    def query_events(
        self,
        event_type: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Query stored events with filters.

        Args:
            event_type: Filter by event type (supports prefix matching), read
                from a stored event's 'type' or 'event_type' key
            start_time: Filter events after this time
            end_time: Filter events before this time
            limit: Maximum number of events to return

        Returns:
            List of matching events
        """
        with self._handling_lock:
            try:
                events = []
                events_file = self.storage_path / "events.jsonl"

                stored = self._open_stored(events_file)
                if stored is None:
                    return events

                with stored as f:
                    for line in f:
                        try:
                            event_data = json.loads(line.strip())

                            # Apply filters
                            if event_type and not self._stored_event_type(
                                event_data
                            ).startswith(event_type):
                                continue

                            if start_time or end_time:
                                event_time = datetime.fromisoformat(
                                    event_data.get("timestamp", "")
                                )
                                if start_time and event_time < start_time:
                                    continue
                                if end_time and event_time > end_time:
                                    continue

                            events.append(event_data)

                            # Apply limit
                            if limit and len(events) >= limit:
                                break

                        except (json.JSONDecodeError, ValueError) as e:
                            self.logger.warning(f"Failed to parse event line: {e}")
                            continue

                return events

            except Exception as e:
                self.logger.error(f"Failed to query events: {e}")
                return []

    def export_data(
        self,
        export_path: str,
        export_format: str = "json",
        include_categories: Optional[List[str]] = None,
    ) -> bool:
        """Export stored data in various formats.

        The export runs flush_all first, which writes the pending events and
        exports and clears the recorded results. The statistics a JSON export
        embeds are the ones that flush_all wrote: their category and result
        counts cover what was stored since the statistics file before it. An
        unknown format fails before the flush_all, so no event or result is
        written or cleared.

        Args:
            export_path: Path to export the data
            export_format: Export format ('json', 'csv', 'xml')
            include_categories: Categories to include in export

        Returns:
            bool: True if export successful, False otherwise
        """
        with self._handling_lock:
            try:
                exporters = {
                    "json": self._export_json,
                    "csv": self._export_csv,
                    "xml": self._export_xml,
                }
                exporter = exporters.get(export_format.lower())
                if exporter is None:
                    raise ValueError(f"Unsupported export format: {export_format}")

                # Flush pending data first
                self.flush_all()

                return exporter(export_path, include_categories)

            except Exception as e:
                reason = e.reason if isinstance(e, RefusedPlaceError) else e
                self.logger.error(f"Failed to export data: {reason}")
                return False

    def _export_json(
        self, export_path: str, include_categories: Optional[List[str]]
    ) -> bool:
        """Export data in JSON format."""
        # The statistics export_data's flush_all has just written. Read anew
        # here, their category and result counts would start at zero again
        statistics_file = self.storage_path / "storage_statistics.json"
        with open(statistics_file, opener=opener_below(self.storage_path)) as f:
            statistics = json.load(f)
        export_data = {
            "metadata": {
                "export_timestamp": datetime.now().isoformat(),
                "storage_path": str(self.storage_path),
                "statistics": statistics,
            },
            "events": {},
        }

        # Include all categories if none specified
        categories = include_categories or list(self.event_categories.keys())

        for category in categories:
            category_file = self.storage_path / f"{category}.jsonl"
            stored = self._open_stored(category_file)
            if stored is not None:
                category_events = []
                with stored as f:
                    for line in f:
                        try:
                            category_events.append(json.loads(line.strip()))
                        except json.JSONDecodeError:
                            continue
                export_data["events"][category] = category_events

        with open(export_path, "w") as f:
            json.dump(export_data, f, indent=2, default=str)

        return True

    def _export_csv(
        self, export_path: str, include_categories: Optional[List[str]]
    ) -> bool:
        """Export data in CSV format."""
        import csv

        with open(export_path, "w", newline="") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(["category", "event_id", "event_type", "timestamp", "data"])

            categories = include_categories or list(self.event_categories.keys())

            for category in categories:
                category_file = self.storage_path / f"{category}.jsonl"
                stored = self._open_stored(category_file)
                if stored is not None:
                    with stored as f:
                        for line in f:
                            try:
                                event_data = json.loads(line.strip())
                                writer.writerow(
                                    [
                                        category,
                                        event_data.get("event_id")
                                        or event_data.get("id", ""),
                                        self._stored_event_type(event_data),
                                        event_data.get("timestamp", ""),
                                        json.dumps(event_data.get("data", {})),
                                    ]
                                )
                            except json.JSONDecodeError:
                                continue

        return True

    def _export_xml(
        self, export_path: str, include_categories: Optional[List[str]]
    ) -> bool:
        """Export data in XML format."""
        try:
            import xml.etree.ElementTree as ET

            root = ET.Element("storage_export")

            # Add metadata
            metadata = ET.SubElement(root, "metadata")
            ET.SubElement(metadata, "export_timestamp").text = (
                datetime.now().isoformat()
            )
            ET.SubElement(metadata, "storage_path").text = str(self.storage_path)

            # Add events
            events_elem = ET.SubElement(root, "events")
            categories = include_categories or list(self.event_categories.keys())

            for category in categories:
                category_elem = ET.SubElement(events_elem, "category", name=category)
                category_file = self.storage_path / f"{category}.jsonl"

                stored = self._open_stored(category_file)
                if stored is not None:
                    with stored as f:
                        for line in f:
                            try:
                                event_data = json.loads(line.strip())
                                event_elem = ET.SubElement(category_elem, "event")

                                for key, value in event_data.items():
                                    if key != "data":
                                        ET.SubElement(event_elem, key).text = str(value)
                                    else:
                                        data_elem = ET.SubElement(event_elem, "data")
                                        data_elem.text = json.dumps(value)

                            except json.JSONDecodeError:
                                continue

            tree = ET.ElementTree(root)
            tree.write(export_path, encoding="utf-8", xml_declaration=True)
            return True

        except ImportError:
            self.logger.error("XML export requires xml.etree.ElementTree")
            return False
        except Exception as e:
            self.logger.error(f"XML export failed: {e}")
            return False

    def _check_disk_space(self):
        """Check the free disk space at most once per ``disk_check_interval``.

        The observer's first event is checked. A failed check counts as a
        check too, so the next one waits for the interval as after a passing
        check. A free space that cannot be read is logged at WARNING. So is
        one from ``disk_critical_threshold`` up to the larger of 1.0 GB and
        twice that, which leaves room to act before the critical error.

        Raises:
            ResourceExhaustionException: If less than
                ``disk_critical_threshold`` GB is free. The reading is kept
                for take_low_disk_reading.
        """
        if not self.resource_monitoring_enabled:
            return

        current_time = time.time()
        if current_time - self.last_disk_check < self.disk_check_interval:
            return
        self.last_disk_check = current_time

        try:
            stat = shutil.disk_usage(str(self.storage_path))
        except OSError as error:
            self.logger.warning(
                "Could not read the free disk space at %s: %s",
                self.storage_path,
                error,
            )
            return
        available_gb = stat.free / (1024**3)

        self.logger.debug(f"Disk space check: {available_gb:.2f}GB available")

        if available_gb < self.disk_critical_threshold:
            self._low_disk = (available_gb, self.disk_critical_threshold)
            raise self._low_disk_error(*self._low_disk)
        # Worked out here: the critical threshold is set after the observer is
        # built
        if available_gb < max(1.0, 2 * self.disk_critical_threshold):
            self.logger.warning(
                f"Low disk space warning: {available_gb:.2f}GB remaining"
            )

    @staticmethod
    def _low_disk_error(
        available_gb: float, threshold_gb: float
    ) -> ResourceExhaustionException:
        """Build the error of a reading below ``disk_critical_threshold``.

        Args:
            available_gb: The free disk space read, in GB.
            threshold_gb: The threshold it was below, in GB.

        Returns:
            The error, which names the reading, the setting and the threshold.
        """
        return ResourceExhaustionException(
            f"Critical: Only {available_gb:.2f}GB disk space remaining, below "
            f"fast_fail.disk_space_threshold_gb ({threshold_gb})",
            "disk_space",
            available_gb,
            threshold_gb,
        )

    def take_low_disk_reading(self) -> Optional[ResourceExhaustionException]:
        """Hand over the last low disk reading, and forget it.

        A check that found less than ``disk_critical_threshold`` GB free leaves
        its reading here, where a later check that finds enough does not clear
        it. The observer keeps the numbers, not the error it raised, whose
        traceback would hold the frames it passed through. An observer built
        again for its path starts without a reading.

        Returns:
            A new error for the last low reading since the previous call, or
            None when there was none.
        """
        with self._handling_lock:
            low_disk, self._low_disk = self._low_disk, None
        return None if low_disk is None else self._low_disk_error(*low_disk)

    def close(self) -> None:
        """Close the observer's storage_observer.log and mark the observer closed.

        Each handler on the observer's logger that writes storage_observer.log
        is closed, so the file is no longer held open once the test is torn
        down. The handlers stay on the logger and the observer stays
        registered for its storage path; release() removes this observer's own
        handler, drops what it holds and forgets it. While the observer is
        closed, an event it handles is still logged to the file, which on_event then
        closes again; a record logged directly to the logger opens the file
        again and leaves it open. A construction at the same storage path, as
        when a test runs again there, hands this observer out again and ends
        the closed state. Calling it again does no harm.
        """
        self._log_closed = True
        self._close_log_handles()

    def release(self) -> None:
        """Forget the observer, detach its log handler and drop what it holds.

        For an observer that is no longer used. First it forgets the
        observer's entry in the per-path registry, so a construction at the
        same path from then on builds a new observer instead of being handed
        this one. Then it removes from the observer's logger the handler this
        observer added for storage_observer.log, and closes it. The logger is
        named after the storage path and outlives the observer, so without this
        a later observer at the same path would add its own handler beside the
        released one's and every line would reach the file twice. The handler
        is found by identity, so any other handler stays: those the logger
        factory gave the logger (the console, a shared log file) and that of
        another observer that writes the same file.

        Last, it waits for an event being handled, then drops, unwritten, the
        events the observer still holds (those not yet written and its event
        categories) and its recorded results. The handler does not wait for
        that event: the lines its handling still logs, as all later ones of
        this observer, reach storage_observer.log only through the handler of
        a later observer at the path. An error in a step goes on to the caller
        once the later steps have run. So does an interrupt; one that ends the
        wait leaves the events held.

        It does not unsubscribe the observer from an event manager: a caller
        does that first, and an event already on its way to the observer by
        then is still handled. Calling it again does no harm, also once a later
        observer is built at the same path.
        """
        try:
            self._forget_registration()
        finally:
            try:
                self._release_log_file_handler()
            finally:
                with self._handling_lock:
                    self.pending_events.clear()
                    for events in self.event_categories.values():
                        events.clear()
                    self.results_manager.clear_results()

    def _storage_log_handlers(self) -> List[Any]:
        """Return the handlers of the observer's logger that write its log."""
        log_file = self.storage_path / "storage_observer.log"
        return [
            handler
            for handler in self.logger.handlers
            if getattr(handler, "filepath", None) == log_file
        ]

    def _close_log_handles(self) -> None:
        """Close each handler of the logger that writes storage_observer.log."""
        for handler in self._storage_log_handlers():
            handler.close()

    @classmethod
    def clear_instances(cls):
        """Clear all singleton instances. Useful for testing and cleanup."""
        if cls._instance_lock:
            with cls._instance_lock:
                cls._instances.clear()
        else:
            cls._instances.clear()

    @classmethod
    def get_instance_count(cls):
        """Get the number of active instances. Useful for monitoring."""
        return len(cls._instances)
