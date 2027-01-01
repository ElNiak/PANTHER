"""Observer Factory Module - Centralized observer creation and management.

Provides the ``ObserverFactory`` class for creating, configuring, and managing
observer instances using Pydantic-validated configuration from the main config
pipeline (``GlobalConfig.observers``).

Default observer types registered at initialization:
    - ``"logger"`` / ``"event_logger"`` --> ``LoggerObserver``
    - ``"metrics"`` --> ``MetricsObserver``
    - ``"storage"`` --> ``StorageObserver``
    - ``"experiment"`` --> ``ExperimentObserver``

Module-level convenience functions:
    - ``get_observer_factory()`` -- get/create the global factory singleton
    - ``create_observer(type, **kwargs)`` -- shorthand for factory creation

Builder functions:
    - ``create_logger()`` -- Create a ``LoggerObserver`` with color/format config
    - ``create_metrics()`` -- Create a ``MetricsObserver`` with collection intervals
    - ``create_storage()`` -- Create a ``StorageObserver`` from the storage config
      (path, format, size cap, compression, backups)
    - ``create_experiment_observer()`` -- Create an ``ExperimentObserver`` with timing/steps

Example:
    Programmatic observer creation::

        factory = get_observer_factory()
        obs = factory.create_observer("metrics", auto_register=True, priority=5)

    Configuration-driven creation::

        factory = get_observer_factory(global_config)
        logger_obs = factory.create_observer("logger", log_level="DEBUG")
"""

import inspect
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Union

from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.observer import (
    ExperimentObserverConfig,
    LoggerObserverConfig,
    MetricsObserverConfig,
    ObserversConfig,
    StorageObserverConfig,
)
from panther.core.events.base.event_base import BaseEvent as Event
from panther.core.observer.base.observer_interface import IObserver
from panther.core.observer.impl import (
    ExperimentObserver,
    LoggerObserver,
    MetricsObserver,
    StorageObserver,
)
from panther.core.observer.management.event_manager import EventManager

if TYPE_CHECKING:
    from panther.core.metrics.metrics_collector import MetricsCollector

# ── Core Factory ─────────────────────────────────────────────────────


class ObserverFactory:
    """Factory for creating and managing observer instances.

    Provides centralized observer creation from the default observer types,
    named instance tracking, and optional auto-registration with the
    ``EventManager``.

    Attributes:
        _registered_types: Maps type name strings to observer classes.
        _observer_instances: Maps instance names to live observer instances.
        _event_manager: Optional EventManager for auto-registration.
        _observer_config: Pydantic-validated ``ObserversConfig`` for default values
            (its defaults when no ``GlobalConfig`` was given).

    Example:
        Create a named instance of a default type::

            factory = ObserverFactory()
            obs = factory.create_observer("metrics", name="obs1", priority=5)
    """

    def __init__(
        self,
        event_manager: Optional[EventManager] = None,
        observer_config: Optional[ObserversConfig] = None,
    ):
        """Initialize ObserverFactory."""
        self.logger = logging.getLogger(__name__)
        self._registered_types: Dict[str, type[IObserver]] = {}  # Observer class types
        self._observer_instances: Dict[str, IObserver] = {}  # Named observer instances
        self._event_manager = event_manager  # Event manager for registering observers
        self._observer_config = (
            observer_config or ObserversConfig()
        )  # Global observer configuration
        self._initialize_default_observers()

    def _initialize_default_observers(self):
        """Initialize default observer types."""
        self._registered_types.update(
            {
                "logger": LoggerObserver,
                "event_logger": LoggerObserver,
                "metrics": MetricsObserver,
                "storage": StorageObserver,
                "experiment": ExperimentObserver,
            }
        )

    def set_event_manager(self, event_manager: EventManager) -> None:
        """Set the event manager for this factory.

        Args:
            event_manager: Event manager instance for registering observers
        """
        self._event_manager = event_manager
        self.logger.debug("Set event manager for observer factory")

    def create_observer(
        self,
        observer_type: str,
        name: Optional[str] = None,
        auto_register: bool = False,
        event_types: Optional[List[Union[str, Event]]] = None,
        priority: int = 0,
        **kwargs: Any,
    ) -> IObserver:
        """Create an observer instance of the specified type.

        Args:
            observer_type: Type of observer to create
            name: Optional name to register the observer with
            auto_register: Whether to automatically register the observer with the event manager
            event_types: Optional list of event types to subscribe to if auto_register is True
            priority: Priority for observer registration if auto_register is True
            **kwargs: Configuration parameters for the observer

        Returns:
            Configured observer instance

        Raises:
            ValueError: If observer type is not registered
        """
        if observer_type not in self._registered_types:
            raise ValueError("Unknown observer type: %s" % observer_type)

        observer_class = self._registered_types[observer_type]

        config = dict(kwargs)

        # Filter config to only include parameters accepted by the constructor
        sig = inspect.signature(observer_class.__init__)
        params = sig.parameters
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            accepted = set(params.keys()) - {"self"}
            config = {k: v for k, v in config.items() if k in accepted}

        try:
            observer = observer_class(**config)
            self.logger.debug("Created observer of type: %s", observer_type)

            # Store observer if name is provided
            if name:
                # Check if observer with this name already exists
                if name in self._observer_instances:
                    self.logger.warning(
                        "Observer with name '%s' already exists. Replacing with new instance.",
                        name,
                    )
                    # The old observer leaves the event manager before the
                    # name points at the new one, so a failed unregister
                    # keeps the old mapping
                    if auto_register:
                        self._unregister_from_event_manager(
                            self._observer_instances[name]
                        )
                self.register_observer(name, observer)

            # Auto-register with event manager if requested and event manager is set
            if auto_register:
                self._register_with_event_manager(observer, event_types, priority)

            return observer
        except (ValueError, TypeError, AttributeError) as e:
            self.logger.error("Failed to create observer %s: %s", observer_type, e)
            raise

    def _unregister_from_event_manager(self, observer: IObserver) -> None:
        """Unregister an observer from the event manager, if one is set.

        Args:
            observer: Observer instance to unregister
        """
        if self._event_manager and hasattr(self._event_manager, "unregister_observer"):
            self._event_manager.unregister_observer(observer)

    def _register_with_event_manager(
        self,
        observer: IObserver,
        event_types: Optional[List[Union[str, Event]]],
        priority: int,
        old_observer: Optional[IObserver] = None,
    ) -> None:
        """Register an observer with the event manager, if one is set.

        Args:
            observer: Observer instance to register
            event_types: Event types to subscribe to (None for all events)
            priority: Priority for the registration
            old_observer: The observer this one replaces under its name; it is
                unregistered from the event manager first
        """
        if not self._event_manager:
            return
        if old_observer is not None:
            self._unregister_from_event_manager(old_observer)
        self._event_manager.register_observer(observer, event_types, priority)
        self.logger.debug(
            "Auto-registered observer with event manager, priority: %d",
            priority,
        )

    def register_observer(self, name: str, observer: IObserver) -> None:
        """Register an existing observer instance with a name.

        Args:
            name: Name to register the observer with
            observer: Observer instance to register
        """
        self._observer_instances[name] = observer
        self.logger.debug("Registered observer instance with name: %s", name)

    def unregister_observer(self, name: str) -> bool:
        """Unregister a named observer.

        Args:
            name: Name of the observer to unregister

        Returns:
            bool: True if observer was found and unregistered, False otherwise
        """
        if name in self._observer_instances:
            del self._observer_instances[name]
            self.logger.debug("Unregistered observer: %s", name)
            return True
        return False

    def get_observer(self, name: str) -> Optional[IObserver]:
        """Get a registered observer by name.

        Args:
            name: Name of the observer to retrieve

        Returns:
            Optional[IObserver]: Observer instance if found, None otherwise
        """
        return self._observer_instances.get(name, None)

    def set_observer_config(self, observer_config: ObserversConfig) -> None:
        """Set the observer configuration for this factory.

        Args:
            observer_config: Observer configuration instance (a null one sets
                ObserversConfig's defaults, as the constructor does)
        """
        self._observer_config = observer_config or ObserversConfig()
        self.logger.debug("Set observer configuration for factory")


# Global factory instance
_observer_factory = None


def get_observer_factory(
    global_config: Optional[GlobalConfig] = None,
) -> ObserverFactory:
    """Get the global observer factory instance.

    Args:
        global_config: Optional global configuration object containing observer configs

    Returns:
        ObserverFactory instance
    """
    global _observer_factory
    if _observer_factory is None:
        observer_config = None
        if global_config and hasattr(global_config, "observers"):
            observer_config = global_config.observers
        _observer_factory = ObserverFactory(observer_config=observer_config)
    elif global_config and hasattr(global_config, "observers"):
        # Update the observer config in the existing factory
        _observer_factory.set_observer_config(global_config.observers)
    return _observer_factory


def create_observer(observer_type: str, **kwargs) -> IObserver:
    """Convenience function to create an observer."""
    factory = get_observer_factory()
    return factory.create_observer(observer_type, **kwargs)


# ── Builder Functions ────────────────────────────────────────────────


def create_logger(
    name: Optional[str] = None,
    global_config: Optional[GlobalConfig] = None,
    auto_register: bool = False,
    event_types: Optional[list] = None,
    priority: int = 0,
    **kwargs: Any,
) -> LoggerObserver:
    """Create an enhanced event-aware logger observer.

    Args:
        name: Optional name to register the observer with
        global_config: Global configuration for the logger
        auto_register: Whether to automatically register the observer with the event manager
        event_types: Optional list of event types to subscribe to if auto_register is True
        priority: Priority for observer registration if auto_register is True
        **kwargs: Additional configuration parameters

    Returns:
        LoggerObserver: Configured logger observer
    """
    factory = get_observer_factory(global_config)

    # The factory's logger section, or its defaults when the section is null
    logger_config = factory._observer_config.logger or LoggerObserverConfig()

    # Use model_dump to get all config fields, then add extra params
    config = logger_config.model_dump(exclude_none=True)
    config["global_config"] = global_config
    config |= kwargs

    # Remove fields that are passed as explicit keyword args to create_observer
    for key in ("priority", "auto_register", "enabled"):
        config.pop(key, None)

    # Use configured priority/auto_register if not explicitly provided
    if priority == 0:
        priority = logger_config.priority
    if not auto_register:
        auto_register = logger_config.auto_register

    return factory.create_observer(
        "logger",
        name=name,
        auto_register=auto_register,
        event_types=event_types,
        priority=priority,
        **config,
    )


def create_metrics(
    name: Optional[str] = None,
    global_config: Optional[GlobalConfig] = None,
    auto_register: bool = False,
    event_types: Optional[list] = None,
    priority: int = 0,
    output_dir: Optional[str] = None,
    metrics_collector: Optional["MetricsCollector"] = None,
    **kwargs: Any,
) -> MetricsObserver:
    """Create an enhanced metrics observer.

    Args:
        name: Optional name to register the observer with
        global_config: Optional global configuration object
        auto_register: Whether to automatically register the observer with the event manager
        event_types: Optional list of event types to subscribe to if auto_register is True
        priority: Priority for observer registration if auto_register is True
        output_dir: Output directory for metrics
        metrics_collector: Optional metrics collector instance
        **kwargs: Configuration parameters

    Returns:
        MetricsObserver: Configured metrics observer
    """
    factory = get_observer_factory(global_config)

    # The factory's metrics section, or its defaults when the section is null
    metrics_config = factory._observer_config.metrics or MetricsObserverConfig()

    # Use model_dump to get all config fields, then add extra params
    config = metrics_config.model_dump(exclude_none=True)
    config["output_dir"] = output_dir
    config["metrics_collector"] = metrics_collector
    config |= kwargs

    # Remove fields that are passed as explicit keyword args to create_observer
    for key in ("priority", "auto_register", "enabled"):
        config.pop(key, None)

    # Use configured priority/auto_register if not explicitly provided
    if priority == 0:
        priority = metrics_config.priority
    if not auto_register:
        auto_register = metrics_config.auto_register

    return factory.create_observer(
        "metrics",
        name=name,
        auto_register=auto_register,
        event_types=event_types,
        priority=priority,
        **config,
    )


def create_storage(
    name: Optional[str] = None,
    global_config: Optional[GlobalConfig] = None,
    output_dir: Optional[str] = None,
    auto_register: bool = False,
    event_types: Optional[list] = None,
    priority: int = 0,
    **kwargs: Any,
) -> StorageObserver:
    """Create an enhanced storage observer.

    The observer raises a resource exhaustion error below the global
    configuration's ``fast_fail.disk_space_threshold_gb`` of free disk space;
    without a global configuration it keeps its own threshold. A newly built
    observer takes the threshold before it is registered with the event
    manager. The observer already built for the storage path is handed back
    instead, and takes the threshold too, while it may already be registered.
    When registering a newly built observer, or one that was closed when it
    was handed back, fails or is interrupted, it is unsubscribed, loses its name
    and is released before the error goes on to the caller. The observer that
    had the name before gets it back, but not its subscription: it was
    unsubscribed to make room. One that was in use when it was handed back is
    not released, but has lost its subscription if it had the same name. It
    keeps the name asked for, and the observer that had that name before is
    neither renamed nor subscribed again.

    Args:
        name: Optional name to register the observer with
        global_config: Optional global configuration object
        output_dir: Output directory for storage
        auto_register: Whether to automatically register the observer with the event manager
        event_types: Optional list of event types to subscribe to if auto_register is True
        priority: Priority for observer registration if auto_register is True
        **kwargs: Additional configuration parameters

    Returns:
        StorageObserver: Configured storage observer
    """
    factory = get_observer_factory(global_config)

    # The factory's storage section, or its defaults when the section is null
    storage_config = factory._observer_config.storage or StorageObserverConfig()

    # Use model_dump to get all config fields, then override storage_path
    config = storage_config.model_dump(exclude_none=True)
    config["storage_path"] = output_dir or config.get("storage_path") or "outputs"
    config |= kwargs

    # Remove fields that are passed as explicit keyword args to create_observer
    for key in ("priority", "auto_register", "enabled"):
        config.pop(key, None)

    # Use configured priority/auto_register if not explicitly provided
    if priority == 0:
        priority = storage_config.priority
    if not auto_register:
        auto_register = storage_config.auto_register

    # The observer takes the threshold before it is registered with the event
    # manager, so it never checks an event at its previous threshold
    old_observer = factory.get_observer(name) if name else None
    observer = factory.create_observer(
        "storage",
        name=name,
        auto_register=False,
        event_types=event_types,
        priority=priority,
        **config,
    )
    try:
        threshold = getattr(
            getattr(global_config, "fast_fail", None), "disk_space_threshold_gb", None
        )
        if threshold is not None:
            observer.disk_critical_threshold = threshold
        if auto_register:
            factory._register_with_event_manager(
                observer, event_types, priority, old_observer
            )
    except BaseException:
        # An observer that was in use before belongs to whoever uses it
        if not observer.in_use_when_handed_out:
            _undo_create_storage(factory, observer, name, old_observer)
        raise
    return observer


def _undo_create_storage(
    factory: ObserverFactory,
    observer: StorageObserver,
    name: Optional[str],
    old_observer: Optional[IObserver],
) -> None:
    """Unsubscribe, unname and release an observer whose registration failed.

    A step that fails is logged at WARNING and the next ones still run, so
    the caller gets the registration's own error. The next ones run also when
    another interrupt ends a step; that interrupt then goes on to the caller.

    Args:
        factory: The factory that built the observer
        observer: The observer built, or one handed back that nobody used
        name: The name it was registered with, if any
        old_observer: The observer that had the name before, which gets it
            back but is not subscribed again; it can be the same observer,
            which then loses the name
    """

    def restore_name():
        if name and old_observer is not None and old_observer is not observer:
            factory.register_observer(name, old_observer)
        elif name:
            factory.unregister_observer(name)

    def run(step):
        try:
            step()
        except Exception as undo_error:
            factory.logger.warning(
                "Undoing a storage observer's failed registration raised: %s",
                undo_error,
            )

    try:
        run(lambda: factory._unregister_from_event_manager(observer))
    finally:
        try:
            run(restore_name)
        finally:
            run(observer.release)


def create_experiment_observer(
    name: Optional[str] = None,
    test_name: Optional[str] = None,
    output_dir: Optional[str] = None,
    global_config: Any = None,
    auto_register: bool = False,
    event_types: Optional[list] = None,
    priority: int = 0,
    **kwargs: Any,
) -> ExperimentObserver:
    """Create an enhanced experiment observer.

    Args:
        name: Optional name to register the observer with
        test_name: Name of the test being observed
        output_dir: Output directory path
        global_config: Global configuration object
        auto_register: Whether to automatically register the observer with the event manager
        event_types: Optional list of event types to subscribe to if auto_register is True
        priority: Priority for observer registration if auto_register is True
        **kwargs: Additional configuration parameters

    Returns:
        ExperimentObserver: Configured experiment observer
    """
    factory = get_observer_factory(global_config)

    # The factory's experiment section, or its defaults when the section is null
    exp_config = factory._observer_config.experiment or ExperimentObserverConfig()

    # Use model_dump to get all config fields, then override specifics
    config = exp_config.model_dump(exclude_none=True)
    config["output_dir"] = output_dir or config.get("output_dir") or "outputs"
    config["test_name"] = test_name or config.get("test_name")
    config["global_config"] = global_config
    config |= kwargs

    # Remove fields that are passed as explicit keyword args to create_observer
    for key in ("priority", "auto_register", "enabled"):
        config.pop(key, None)

    # Use configured priority/auto_register if not explicitly provided
    if priority == 0:
        priority = exp_config.priority
    if not auto_register:
        auto_register = exp_config.auto_register

    return factory.create_observer(
        "experiment",
        name=name,
        auto_register=auto_register,
        event_types=event_types,
        priority=priority,
        **config,
    )


__all__ = [
    # Core factory
    "ObserverFactory",
    "get_observer_factory",
    "create_observer",
    # Builder functions
    "create_logger",
    "create_metrics",
    "create_storage",
    "create_experiment_observer",
]
