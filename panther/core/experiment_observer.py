"""Experiment Observer Mixin for PANTHER framework.

This module contains the ExperimentObserverMixin class which provides observer setup
and management functionality that can be mixed into the ExperimentManager.
"""

import logging
from functools import cached_property
from typing import Callable, List, Optional

from panther.config.core.models.observer import LoggerObserverConfig
from panther.core.observer.base.observer_interface import IObserver
from panther.core.observer.factory import (
    create_experiment_observer,
    create_logger,
    create_metrics,
    create_storage,
    get_observer_factory,
)
from panther.core.observer.impl.command_audit_observer import CommandAuditObserver
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.utils.logger_factory import level_number

# The ids an experiment registers its recorders (observers) under, in the event
# manager's experiment scope
RECORDER_IDS = (
    "experiment_state_observer",
    "experiment_logger",
    "experiment_debug_logger",
    "experiment_metrics",
    "experiment_command_audit",
    "experiment_storage",
)

# The names the observer factory keeps an experiment's recorders by. The
# experiment observer has no id: only its name and its class tell it
RECORDER_NAMES = ("experiment_logger", "experiment_metrics", "experiment_observer")


class _ExperimentMark:
    """Tells whose recorder an observer is; each experiment has one of its own.

    It is kept on each recorder the experiment builds, so it still tells once
    the experiment's manager is gone. An observer without one is not PANTHER's
    recorder, whatever id or name it is registered under.
    """


def _mark_of(observer: Optional[IObserver]) -> Optional[_ExperimentMark]:
    """Return the mark of the experiment that built an observer, if one did."""
    mark = getattr(observer, "_experiment_mark", None)
    return mark if isinstance(mark, _ExperimentMark) else None


class ExperimentObserverMixin:
    """Mixin class that provides observer setup and management functionality.

    This mixin centralizes all observer-related functionality that was previously
    scattered in the ExperimentManager class. It can be mixed into any class that
    needs observer management capabilities.

    Required attributes on the class using this mixin:
    - global_config: Global configuration object
    - experiment_name: Name of the experiment
    - logs_dir: Directory for log outputs
    - log_level: Logging level
    - event_manager: Event manager instance
    - workflow_tracker: Workflow state tracker
    - experiment_emitter: Experiment event emitter
    - logger: Logger instance
    - metrics_collector: Optional metrics collector
    """

    # Whether this experiment closed the recorders of an earlier one
    _took_over_recorders = False

    @cached_property
    def _own_mark(self) -> _ExperimentMark:
        """The mark on each recorder this experiment builds."""
        return _ExperimentMark()

    def _setup_observers(self):
        """Sets up the observers for the experiment manager.

        It first closes the recorders an earlier experiment of this process left
        registered, also those this one's configuration turns off.
        """
        try:
            self._take_over_recorders()
            self.setup_observer()
        except Exception as e:
            # Emit error event with all necessary information for metrics
            self.experiment_emitter.emit_finished_early(
                reason=f"Observer Setup Error: {type(e).__name__}",
                details={
                    "phase": "observer_setup",
                    "error_type": type(e).__name__,
                    "error_message": str(e),
                    "component": "experiment_manager",
                    "experiment_name": self.experiment_name,
                },
            )
            self.logger.error("Failed to set up observers: %s", e, exc_info=True)
            raise

    def setup_observer(self):
        """Main observer setup method that coordinates all observer creation."""
        self.register_state_event_observer()
        enabled = self.global_config.observers.get_enabled_observers()

        if "logger" in enabled:
            if self.log_level <= logging.DEBUG:
                self.logger.debug(
                    "Skipping regular logger creation - debug logger will be created instead to avoid duplicates"
                )
            else:
                self.create_logger_observer()

        if "metrics" in enabled:
            try:
                self.register_metric()
            except Exception as metrics_error:  # pylint: disable=broad-exception-caught
                self.logger.warning(
                    "Failed to create metrics observer: %s. Using default configuration instead.",
                    metrics_error,
                )

        if "experiment" in enabled:
            # Create an experiment observer to handle experiment-specific events
            self._create_named_recorder(
                create_experiment_observer,
                name="experiment_observer",
                auto_register=True,
                priority=101,  # Higher priority to ensure it gets events first
                output_dir=str(self.logs_dir),
                test_name=self.experiment_name,
                track_timing=True,
                track_steps=True,
            )
            self.logger.info("Registered ExperimentObserver")

        if "command_audit" in enabled:
            self.register_command_audit_observer()

        if "storage" in enabled:
            self.register_storage_observer()

        # Create a logger observer with debug mode if debug logging is enabled
        if self.log_level <= logging.DEBUG:
            self.register_debug_logger()

        self.logger.info("Observers set up for experiment: %s", self.experiment_name)

    def _take_over_recorders(self) -> None:
        """Close the recorders an earlier experiment left registered, if any.

        The event manager and the observer factory are the process's own, so the
        recorders of an experiment that was never cleaned up stay in them and
        would go on writing, into its folder, what this experiment sends. They
        are found there and not through the earlier manager, which can be gone.
        One INFO line then says so, also when an interrupt ends the closing;
        without such a recorder nothing is done or logged. An observer that
        PANTHER did not build stays registered, also under one of their ids.

        An earlier experiment that still runs has no event log, stored events,
        results or resource samples of its own from here on. That stays so when
        this experiment then fails to start, which a WARNING says.
        """
        recorders = self._find_recorders()
        if not recorders:
            return
        folders = {
            str(folder)
            for folder in (
                getattr(recorder, "storage_path", None)
                or getattr(recorder, "output_dir", None)
                for recorder in recorders
            )
            if folder
        }
        self._took_over_recorders = True
        try:
            self._release_recorders(recorders)
        finally:
            self.logger.info(
                "Closed the recorders that an earlier experiment left registered%s",
                f" ({', '.join(sorted(folders))})" if folders else "",
            )

    def _find_recorders(self) -> List[IObserver]:
        """Return the recorders registered as an experiment's, each one once.

        Returns:
            Those under an experiment's ids, then those that only the observer
            factory names, whichever experiment built them. An observer that
            PANTHER did not build is left out, whatever its id or name.
        """
        registered = [
            self.event_manager.get_registered_observer(observer_id)
            for observer_id in RECORDER_IDS
        ]
        factory = get_observer_factory()
        recorders = []
        for recorder in [held[0] for held in registered if held is not None] + [
            factory.get_observer(name) for name in RECORDER_NAMES
        ]:
            if _mark_of(recorder) is not None and not any(
                recorder is found for found in recorders
            ):
                recorders.append(recorder)
        return recorders

    def _recorders_are_anothers(self) -> bool:
        """Tell whether the recorders registered now are another experiment's.

        Returns:
            True once a later experiment has taken over, until its cleanup;
            False when none is registered. An observer that PANTHER did not
            build does not count, whatever its id.
        """
        return any(
            _mark_of(recorder) is not self._own_mark
            for recorder in self._find_recorders()
        )

    def _release_own_recorders(self) -> None:
        """Release the recorders this experiment registered, and no other's.

        For a manager whose constructor failed, which no cleanup follows. One
        that failed before it took over leaves an earlier experiment's alone.
        One that failed after it leaves nobody's, which a WARNING says.
        """
        if getattr(self, "event_manager", None) is None:
            return
        try:
            recorders = [
                recorder
                for recorder in self._find_recorders()
                if _mark_of(recorder) is self._own_mark
            ]
            if recorders:
                self._release_recorders(recorders)
        finally:
            if self._took_over_recorders:
                self.logger.warning(
                    "Experiment %s failed to start after it had closed the "
                    "recorders of an earlier experiment: an earlier one that "
                    "still runs records no more events, results or resource "
                    "samples",
                    self.experiment_name,
                )

    def _release_recorders(self, recorders: List[IObserver]) -> None:
        """Unregister recorders, then close each one, after storing what it holds.

        They are unsubscribed, and their ids and names dropped, before the first
        one is closed, so no event sent from then on reaches them; one already
        on its way from another thread still can. Every other observer stays
        registered. An error of one is logged at WARNING and the next ones
        follow. They follow also when an interrupt ends one, which then goes on
        to the caller. Closing a metrics observer that monitors waits for its
        threads, at most its publish_interval and one second.

        Args:
            recorders: The recorders ``_find_recorders`` returned
        """
        try:
            self.event_manager.remove_from_scope(recorders, "experiment")
            factory = get_observer_factory()
            for name in RECORDER_NAMES:
                named = factory.get_observer(name)
                if any(named is recorder for recorder in recorders):
                    factory.unregister_observer(name)
        finally:
            self._close_recorders(recorders)

    def _close_recorders(self, recorders: List[IObserver]) -> None:
        """Close unregistered recorders one by one, whatever ends one of them.

        Args:
            recorders: The recorders to close; a storage observer is released
                once it wrote what it held, and one without a ``close`` holds
                nothing open
        """
        if not recorders:
            return
        recorder, *others = recorders
        try:
            if isinstance(recorder, StorageObserver):
                try:
                    # Waits for an event being handled. One hold for both: an
                    # event handled between the two would be dropped without
                    # being stored or counted
                    with recorder._handling_lock:
                        self._store_held_events(recorder)
                        recorder.release()
                finally:
                    # Also when an interrupt ends the wait for the lock;
                    # a second release does no harm
                    recorder.release()
            elif callable(getattr(recorder, "close", None)):
                recorder.close()
        except Exception as error:  # pylint: disable=broad-exception-caught
            self.logger.warning(
                "Closing the %s of an experiment failed: %s",
                type(recorder).__name__,
                error,
            )
        finally:
            self._close_recorders(others)

    def _store_held_events(self, observer: StorageObserver) -> None:
        """Have a storage observer write what it holds into its own folder.

        Recorded test results are exported with the statistics, as at the end of
        a run. Without any, only the events are written: a second export would
        be empty, and its statistics would replace those of a run that ended.
        One WARNING says how many events and results were not written, as when
        the folder is gone or the observer's max_storage_size is reached; they
        are then lost. It counts the events missing in events.jsonl, not the
        lines missing in the category files. A failed write of an event raises
        nothing, so they are counted; an error that is raised is logged at
        WARNING too.

        Args:
            observer: The unsubscribed observer, whose handling lock the caller
                holds, so an event it was still handling is among those it holds
        """
        events = len(observer.pending_events)
        results = len(observer.results_manager.get_all_results())
        stored = observer.storage_stats["events_stored"]
        files = set(observer._written_files)
        try:
            if results:
                observer.flush_all()
            else:
                observer._flush_pending_events()
                observer._write_held_categories()
        except Exception as error:  # pylint: disable=broad-exception-caught
            self.logger.warning(
                "Storing what an experiment's storage observer held in %s "
                "failed: %s",
                observer.storage_path,
                error,
            )
        events -= observer.storage_stats["events_stored"] - stored
        if any(
            path.name.startswith("test_results_")
            for path in observer._written_files - files
        ):
            results = 0
        if events or results:
            self.logger.warning(
                "%d events and %d test results that an experiment's storage "
                "observer held were not written to %s and are lost",
                events,
                results,
                observer.storage_path,
            )

    def _mark_recorder(self, observer: IObserver) -> None:
        """Mark an observer as a recorder this experiment built."""
        observer._experiment_mark = self._own_mark

    def _create_named_recorder(
        self, create: Callable[..., IObserver], name: str, **settings
    ) -> IObserver:
        """Create a recorder that the observer factory names, and mark it.

        It is marked also when its creation fails or is interrupted after the
        factory named it, so that whoever cleans up finds it.

        Args:
            create: The factory module's function that creates it
            name: The name to give it in the factory
            **settings: The other arguments of that function

        Returns:
            The recorder created
        """
        factory = get_observer_factory()
        named_before = factory.get_observer(name)
        try:
            return create(name=name, global_config=self.global_config, **settings)
        finally:
            named = factory.get_observer(name)
            if named is not None and named is not named_before:
                self._mark_recorder(named)

    def _register_recorder(
        self,
        observer: IObserver,
        observer_id: str,
        priority: Optional[int] = None,
    ) -> bool:
        """Register a recorder of this experiment, or close it if it is not used.

        It is not used when another observer holds the id, which one DEBUG line
        says, or when its registration fails or is interrupted, whose error goes
        on to the caller. It is unsubscribed then too, since it subscribed
        itself when its ``auto_register`` is on.

        Args:
            observer: The recorder built
            observer_id: The id to register it under, for every event
            priority: Its priority; None takes the observer's own

        Returns:
            Whether the id points at this recorder
        """
        registered = None
        try:
            self._mark_recorder(observer)
            registered = self.event_manager.register_observer_once(
                observer=observer,
                observer_id=observer_id,
                scope="experiment",
                event_types=None,
                priority=priority,
            )
        finally:
            if registered is not observer:
                self._close_unused_recorder(observer, observer_id)
        if registered is observer:
            return True
        self.logger.debug(
            "Did not register the %s built for %s: '%s' is already registered",
            type(observer).__name__,
            self.logs_dir,
            observer_id,
        )
        return False

    def _close_unused_recorder(self, observer: IObserver, observer_id: str) -> None:
        """Unsubscribe, unname and close a recorder that is not registered.

        Args:
            observer: The recorder; one that the id points at all the same, as
                when an interrupt falls right after the id is taken, is left
            observer_id: The id, which is also its name in the observer factory
                when it has one
        """
        held = self.event_manager.get_registered_observer(observer_id)
        if held is not None and held[0] is observer:
            return
        try:
            self.event_manager.unregister_observer(observer)
            factory = get_observer_factory()
            if factory.get_observer(observer_id) is observer:
                factory.unregister_observer(observer_id)
        finally:
            self._close_recorders([observer])

    def create_logger_observer(self):
        """Create and register a logger observer for the experiment."""
        try:
            # Get log level from observer config if available, otherwise fallback to global log level
            observer_log_level = (
                self.global_config.observers.logger.log_level
                if hasattr(self.global_config, "observers")
                and hasattr(self.global_config.observers, "logger")
                else logging.getLevelName(self.log_level)
            )
            global_log_level = logging.getLevelName(self.log_level)

            # Use the more restrictive log level (higher numeric value = more restrictive)
            observer_level_numeric = level_number(
                observer_log_level, default=logging.INFO
            )
            global_level_numeric = level_number(global_log_level, default=logging.INFO)
            log_level = (
                global_log_level
                if global_level_numeric >= observer_level_numeric
                else observer_log_level
            )

            if global_level_numeric > observer_level_numeric:
                self.logger.debug(
                    f"Using global log level '{global_log_level}' instead of observer level '{observer_log_level}' (more restrictive)"
                )

            # Use the standalone function to create a logger
            event_logger = self._create_named_recorder(
                create_logger,
                name="experiment_logger",
                auto_register=False,  # Manual registration to avoid duplicates
                log_level=log_level,  # Use observer-specific log level
                output_file=str(self.logs_dir / "event_log.log"),
                enable_colors=True,
                include_event_id=True,
            )
            # Manually register the logger observer using register_observer_once for proper tracking
            if self._register_recorder(event_logger, "experiment_logger", priority=0):
                self.logger.info("Registered LoggerObserver")
        except Exception as logger_error:  # pylint: disable=broad-exception-caught
            self.logger.warning(
                "Failed to create logger observer: %s. Falling back to basic observer.",
                logger_error,
            )

    def register_metric(self):
        """Register a metrics observer for the experiment."""
        self.logger.info("Creating metrics observer")
        # Get metrics observer log level if available
        # Respect global log level if it's more restrictive (higher level) than observer-specific level
        observer_metrics_log_level = (
            self.global_config.observers.metrics.log_level
            if hasattr(self.global_config, "observers")
            and hasattr(self.global_config.observers, "metrics")
            else "INFO"
        )
        global_log_level = logging.getLevelName(self.log_level)

        # Use the more restrictive log level (higher numeric value = more restrictive)
        observer_level_numeric = level_number(
            observer_metrics_log_level, default=logging.INFO
        )
        global_level_numeric = level_number(global_log_level, default=logging.INFO)
        metrics_log_level = (
            global_log_level
            if global_level_numeric >= observer_level_numeric
            else observer_metrics_log_level
        )

        if global_level_numeric > observer_level_numeric:
            self.logger.debug(
                f"Using global log level '{global_log_level}' instead of metrics observer level '{observer_metrics_log_level}' (more restrictive)"
            )

        # Use the standalone function to create a metrics observer
        metrics_observer = self._create_named_recorder(
            create_metrics,
            name="experiment_metrics",
            auto_register=False,  # Manual registration for proper tracking
            output_dir=str(self.logs_dir),
            metrics_collector=self.metrics_collector,
            log_level=metrics_log_level,  # Use observer-specific log level
        )
        # Manually register the metrics observer using register_observer_once for proper tracking
        if self._register_recorder(metrics_observer, "experiment_metrics", priority=0):
            self.logger.info("Registered metrics observer")

    def register_debug_logger(self):
        """Register a debug logger observer for detailed event tracking."""
        try:
            from panther.core.observer import (  # pylint: disable=import-outside-toplevel
                LoggerObserver,
            )

            # Its output follows observers.logger's output settings
            logger_config = (
                self.global_config.observers.logger or LoggerObserverConfig()
            )

            # Create single debug logger that serves as the main logger
            debug_observer = LoggerObserver(
                global_config=self.global_config,
                output_file=str(self.logs_dir / "event_debug.log"),
                log_level="DEBUG",
                debug_mode=True,
                track_event_history=True,
                max_history_size=2000,
                enable_colors=True,
                include_event_id=True,
                log_to_file=logger_config.log_to_file,
                log_to_console=logger_config.log_to_console,
                file_rotation=logger_config.file_rotation,
                max_file_size=logger_config.max_file_size,
                backup_count=logger_config.backup_count,
                include_data=logger_config.include_data,
                include_timestamp=logger_config.include_timestamp,
                max_data_length=logger_config.max_data_length,
                importance_threshold=logger_config.importance_threshold,
            )
            # Use register_observer_once to prevent duplicates
            if self._register_recorder(
                debug_observer, "experiment_debug_logger", priority=0
            ):
                self.logger.info(
                    "Registered single LoggerObserver with debug mode for detailed event tracking"
                )
        except Exception as debug_error:  # pylint: disable=broad-exception-caught
            self.logger.warning(
                "Failed to create debug observer: %s. Event debugging will be limited.",
                debug_error,
            )

    def register_command_audit_observer(self):
        """Register the experiment's command audit observer.

        It records, in ``command_audit.json`` in the experiment directory, the
        commands each Docker Compose service's entrypoint receives, per phase
        and test (and those a service still sends as it generates them), the
        execution environments' changes to a service's commands, listed per
        service, and each configuration file rendered. It is registered in the
        experiment scope, which cleanup releases after logging the audit's
        summary line when the audit wrote its file. Like the other optional
        observers, a failure to build it
        is logged and the experiment goes on without it.
        """
        try:
            registered = self._register_recorder(
                CommandAuditObserver(output_dir=self.logs_dir),
                "experiment_command_audit",
            )
        except Exception as audit_error:
            self.logger.warning(
                "Failed to create the command audit observer: %s. "
                "No command_audit.json will be written.",
                audit_error,
            )
            return
        if registered:
            self.logger.info("Registered CommandAuditObserver")

    def register_storage_observer(self):
        """Register the experiment's storage observer.

        It stores the events it receives up to the run's end event in the
        experiment directory, beside the test directories where each test's
        own storage observer writes, and on the run's ``experiment.completed``
        or ``experiment.failed`` it writes the run's test results
        (``test_results_<timestamp>``) and its storage statistics there. A dry
        run sends no end event, so it writes no export. It is registered in
        the experiment scope, which cleanup releases after releasing the
        observer: it is unsubscribed, the events it still holds are dropped
        unwritten, its ``storage_observer.log`` is closed, its handler for that
        file leaves its logger and its storage path's registry entry is
        forgotten. Under ``observers.storage.auto_register: true`` it is
        already subscribed when it is built. Like the other optional observers,
        a failure to build or register it is logged and the experiment goes on
        without it; an interrupt goes on to the caller. An observer it built is
        released in both cases, unless the ``experiment_storage`` id already
        points at it. When another observer already holds that id, that
        observer stays registered and the one built here is released; the setup
        closes an earlier experiment's before it comes here. An observer that
        was already in use at the experiment directory is not released, and is
        not marked as this experiment's recorder.
        """
        stays_registered = False
        try:
            observer = create_storage(
                global_config=self.global_config,
                auto_register=False,
                storage_path=str(self.logs_dir),
            )
            try:
                if not observer.in_use_when_handed_out:
                    self._mark_recorder(observer)
                registered = self.event_manager.register_observer_once(
                    observer=observer,
                    observer_id="experiment_storage",
                    scope="experiment",
                    event_types=None,
                    priority=20,
                )
            except BaseException:
                stays_registered = self._release_unregistered_storage_observer(
                    observer, "Registering the experiment's StorageObserver failed"
                )
                raise
        except Exception as storage_error:
            self.logger.warning(
                "Failed to create the experiment's storage observer: %s.%s",
                storage_error,
                (
                    ""
                    if stays_registered
                    else " No experiment-level storage export will be written."
                ),
            )
            return
        if registered is not observer:
            self._release_unregistered_storage_observer(
                observer,
                "Did not register the experiment's StorageObserver: "
                "'experiment_storage' is already registered (storage path: "
                f"{getattr(registered, 'storage_path', None)})",
            )
            return
        self.logger.debug("Registered the experiment's StorageObserver")

    def _release_storage_observer(self, observer):
        """Unsubscribe and release a storage observer the experiment built.

        It is unsubscribed from the event manager, also when it subscribed
        itself (``observers.storage.auto_register: true``) and when another id
        names it too, then released: its storage path's entry in the per-path
        registry is forgotten, its ``storage_observer.log`` is closed and its
        handler for that file leaves its logger, so a later experiment at the
        same folder builds its own observer and logs each line once. The events
        it still holds (those not yet written, its event categories and its
        recorded results) are dropped unwritten. The experiment scope's release
        then drops its id, and nothing in the experiment keeps the observer or
        what it held.

        The event manager's lock is given back before the release takes the
        observer's own, which a thread that handles an event holds: the two are
        never held together here, so neither thread can block the other. The
        observer is released also when unsubscribing it raises.

        Args:
            observer: The StorageObserver to unsubscribe and release
        """
        try:
            self.event_manager.unregister_observer(observer)
        finally:
            observer.release()

    def _release_unregistered_storage_observer(self, observer, reason: str) -> bool:
        """Release a storage observer that the setup built and will not use.

        One that was in use when create_storage handed it out is not released,
        nor one that the ``experiment_storage`` id already points at, as when an
        interrupt falls right after the id is taken. When the event manager
        cannot say who holds the id, the observer counts as not registered. One
        line says what became of it. A question or a release that fails is
        logged at WARNING with its error, and the setup goes on, or raises what
        stopped the registration.

        Args:
            observer: The StorageObserver that create_storage returned
            reason: Why the setup will not use it, which opens the line

        Returns:
            bool: Whether the id points at the observer, which then stays
            registered and writes the experiment's export
        """
        registered = False
        outcome = "released"
        try:
            held = self.event_manager.get_registered_observer("experiment_storage")
            registered = held is not None and held[0] is observer
        except Exception as question_error:  # pylint: disable=broad-exception-caught
            self.logger.warning(
                "Asking which observer holds 'experiment_storage' failed: %s",
                question_error,
            )
        finally:
            # Also when an interrupt ends the question
            if registered:
                outcome = "registered all the same and is not released"
            elif observer.in_use_when_handed_out:
                outcome = "in use elsewhere and is not released"
            else:
                try:
                    self._release_storage_observer(observer)
                except Exception as error:  # pylint: disable=broad-exception-caught
                    outcome = None
                    self.logger.warning(
                        "%s; releasing the one built for %s failed: %s",
                        reason,
                        self.logs_dir,
                        error,
                    )
        if outcome:
            self.logger.debug(
                "%s; the one built for %s is %s", reason, self.logs_dir, outcome
            )
        return registered

    def register_state_event_observer(self):
        """Register StateEventObserver to sync state with events."""
        # Register StateEventObserver to sync state with events
        from panther.core.observer.impl import (  # pylint: disable=import-outside-toplevel
            StateEventObserver,
        )

        # Registered at the observer's own priority (get_priority)
        self.state_observer = StateEventObserver(self.workflow_tracker)
        if self._register_recorder(self.state_observer, "experiment_state_observer"):
            self.logger.info(
                "Registered StateEventObserver for event-driven state management"
            )
