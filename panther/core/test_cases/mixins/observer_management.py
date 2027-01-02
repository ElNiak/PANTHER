"""Observer management functionality for test cases."""

from typing import List, Optional

from panther.core.observer.factory import (
    create_logger,
    create_metrics,
    create_storage,
    get_observer_factory,
)
from panther.core.observer.impl.experiment_observer import ExperimentObserver


class ObserverManagementMixin:
    """Mixin providing observer management capabilities for test cases."""

    def __init__(self, *args, **kwargs):
        """Initialize the mixin."""
        super().__init__(*args, **kwargs)
        # Initialize registered_observers if not already set
        if not hasattr(self, "registered_observers"):
            self.registered_observers: List[str] = []

    def setup_observers(self) -> None:
        """Set up and register default observers for the test case.

        This method sets up the standard observers for logging, metrics, storage,
        and experiment tracking using the enhanced observer registry system.
        """
        self.logger.debug("Setting up observers for test case")
        self._setup_logger_observer()
        self._setup_metrics_observer()
        self._setup_storage_observer()
        # Note: ExperimentObserver is registered at the experiment level

    def _setup_logger_observer(self) -> None:
        """Set up the logger observer."""
        # A null observers.logger counts as disabled, as in get_enabled_observers
        logger_config = self.global_config.observers.logger
        if logger_config is None or not logger_config.enabled:
            return

        try:
            logger_id = f"test_logger_{self.test_name}"

            if existing_logger_observers := [
                obs_id
                for obs_id in [
                    "experiment_logger",
                    "experiment_debug_logger",
                    logger_id,
                ]
                if self.event_manager.has_observer(obs_id)
            ]:
                self.logger.debug(
                    f"Logger observer already exists: {existing_logger_observers[0]}. Skipping test-specific logger observer to avoid duplicates."
                )
                return

            # Check if test-specific observer already exists
            if not self.event_manager.has_observer(logger_id):
                self.logger.debug("Creating enhanced logger observer")

                # Get log level from observer config
                log_level = (
                    self.global_config.observers.logger.log_level
                    if hasattr(self.global_config.observers.logger, "log_level")
                    else self.log_level
                )

                observer = create_logger(
                    name=logger_id,
                    global_config=self.global_config,
                    auto_register=False,
                    log_level=log_level,
                    enable_colors=True,
                    output_file=str(self.test_experiment_dir / "event_log.log"),
                    correlation_tracking=True,
                )

                self.event_manager.register_observer_once(
                    observer=observer,
                    observer_id=logger_id,
                    scope="test",
                    event_types=None,
                    priority=0,
                )

                self.registered_observers.append(logger_id)
                self.logger.debug("Registered enhanced logger observer")
            else:
                self.logger.debug("Logger observer already exists")

        except Exception as e:
            self.logger.warning(f"Failed to create logger observer: {e}")

    def _setup_metrics_observer(self) -> None:
        """Set up the metrics observer."""
        # A null observers.metrics counts as disabled, as in get_enabled_observers
        metrics_config = self.global_config.observers.metrics
        if metrics_config is None or not metrics_config.enabled:
            return

        try:
            metrics_id = f"test_metrics_{self.test_name}"

            if existing_metrics_observers := [
                obs_id
                for obs_id in ["experiment_metrics", metrics_id]
                if self.event_manager.has_observer(obs_id)
            ]:
                self.logger.debug(
                    f"Metrics observer already exists: {existing_metrics_observers[0]}. Skipping test-specific metrics observer to avoid duplicates."
                )
                return

            # Check if test-specific observer already exists
            if not self.event_manager.has_observer(metrics_id):
                self.logger.info("Creating enhanced metrics observer")
                # Get metrics observer log level
                metrics_log_level = (
                    self.global_config.observers.metrics.log_level
                    if hasattr(self.global_config.observers.metrics, "log_level")
                    else "INFO"
                )

                # Ensure metrics directory exists
                metrics_dir = self.test_experiment_dir / "metrics"
                metrics_dir.mkdir(parents=True, exist_ok=True)

                # The other settings come from observers.metrics, as for the
                # experiment-level metrics observer
                observer = create_metrics(
                    name=metrics_id,
                    global_config=self.global_config,
                    auto_register=False,
                    output_dir=str(metrics_dir),
                    log_level=metrics_log_level,
                )

                self.event_manager.register_observer_once(
                    observer=observer,
                    observer_id=metrics_id,
                    scope="test",
                    event_types=None,
                    priority=10,
                )

                self.registered_observers.append(metrics_id)
                self.logger.debug("Registered enhanced metrics observer")
            else:
                self.logger.debug("Metrics observer already exists")

        except Exception as e:
            self.logger.warning(f"Failed to create metrics observer: {e}")

    def _setup_storage_observer(self) -> None:
        """Set up the storage observer."""
        # A null observers.storage counts as disabled, as in get_enabled_observers
        storage_config = self.global_config.observers.storage
        if storage_config is None or not storage_config.enabled:
            return

        try:
            storage_id = f"test_storage_{self.test_name}"

            # Check if observer already exists
            if not self.event_manager.has_observer(storage_id):
                self.logger.info("Creating enhanced storage observer")

                observer = create_storage(
                    name=storage_id,
                    global_config=self.global_config,
                    auto_register=False,
                    storage_path=str(self.test_experiment_dir),
                )

                self.event_manager.register_observer_once(
                    observer=observer,
                    observer_id=storage_id,
                    scope="test",
                    event_types=None,
                    priority=20,
                )

                self.registered_observers.append(storage_id)
                self.logger.debug("Registered enhanced storage observer")
            else:
                self.logger.debug("Storage observer already exists")

        except Exception as e:
            self.logger.warning(f"Failed to create storage observer: {e}")

    def teardown_observers(self) -> None:
        """Flush the test's storage observer, then unregister and close each observer.

        The test's storage observer writes its results and statistics (and a
        backup when auto_backup is on) before any observer is unregistered or
        closed. An observer that has a ``close`` method is closed once it is
        unregistered: the logger observer closes its log files, the storage
        observer its storage_observer.log, and the metrics observer stops its
        monitoring and removes its metrics_observer.log handler from the
        shared 'MetricsObserver' logger. This method should be called in the
        finally block of the test run.
        """
        self._flush_storage_observer()
        try:
            factory = get_observer_factory()

            for observer_name in self.registered_observers:
                observer = factory.get_observer(observer_name)
                if factory.unregister_observer(observer_name):
                    self.logger.debug(f"Unregistered observer '{observer_name}'")
                else:
                    self.logger.warning(
                        f"Failed to unregister observer '{observer_name}'"
                    )
                close = getattr(observer, "close", None)
                if callable(close):
                    # A close that fails must not stop the other observers' teardown
                    try:
                        close()
                    except Exception as close_error:
                        self.logger.warning(
                            f"Failed to close observer '{observer_name}': {close_error}"
                        )

            self.registered_observers.clear()
            self.logger.debug("Unregistered all observers after test completion")

        except Exception as e:
            self.logger.error(f"Error during observer cleanup: {e}")
            # Continue with cleanup even if observer unregistration fails

    def _flush_storage_observer(self) -> None:
        """Flush the test's storage observer, then back it up when auto_backup is on.

        A flush or backup that fails is logged at WARNING and does not stop the
        teardown.
        """
        try:
            storage_id = f"test_storage_{self.test_name}"
            registered = self.event_manager.get_registered_observer(storage_id)
            if registered is None:
                return
            storage_observer = registered[0]
            storage_observer.flush_all()
            if storage_observer.auto_backup:
                storage_observer.backup_data()
        except Exception as e:
            self.logger.warning(f"Failed to flush the test's storage observer: {e}")

    def get_experiment_observer(self) -> Optional[ExperimentObserver]:
        """Get the ExperimentObserver instance from the event manager.

        Returns:
            Optional[ExperimentObserver]: The experiment observer instance, or None if
            there is none
        """
        if not hasattr(self, "event_manager") or self.event_manager is None:
            self.logger.warning(
                "No event_manager available for getting experiment observer"
            )
            return None

        experiment_observer = self.event_manager.get_observer_by_type(
            ExperimentObserver
        )

        if experiment_observer is None:
            # A null observers.experiment counts as disabled, as in
            # get_enabled_observers
            experiment_config = self.global_config.observers.experiment
            if experiment_config is not None and experiment_config.enabled:
                self.logger.warning("No ExperimentObserver found in event_manager")
            else:
                # Turned off in observers.experiment: its absence is expected
                self.logger.debug(
                    "No ExperimentObserver: observers.experiment is disabled"
                )

        return experiment_observer
