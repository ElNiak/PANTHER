"""Event Manager Module - Central event coordination for PANTHER.

Provides the ``EventManager`` singleton that coordinates all event distribution
in the framework. Observers register interest in event types and receive
notifications through a priority-ordered, thread-safe dispatch pipeline.

Event distribution flow::

    notify(event)
      |
      +--> Exact-copy detection (same type, entity and data values; top-level
      |    values are compared by their text, a ``timestamp`` key is not)
      +--> Event validation (calls event.validate() if present)
      +--> History recording (bounded to 1000 events)
      +--> Observer matching:
      |      +--> Exact event type match
      |      +--> Hierarchical parent match (e.g. "test" matches "test.start")
      |      +--> Global observers (receive all events)
      +--> Priority-sorted notification (highest first)
      +--> Error isolation (observer failures logged, not propagated)

Performance characteristics:
    - O(log n) observer lookup via priority sorting
    - O(1) content-based duplicate detection with bounded cache (10k entries)
    - Bounded event history (default 1000 events) with automatic cleanup
    - Thread safety via RLock (~1-5us per event in typical usage)

Module-level convenience function:
    ``get_event_manager()`` -- returns the EventManager singleton.

See Also:
    `panther.core.observer.base.observer_interface.IObserver`
    `panther.core.observer.factory.ObserverFactory`
"""

import threading
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple, Type

from panther.core.events.base.event_base import BaseEvent
from panther.core.observer.base.observer_interface import IObserver
from panther.core.utils.logging_mixin import LoggerMixin


class EventManager(LoggerMixin):
    """Central event coordination system for PANTHER framework.

    Singleton event bus supporting observer registration, prioritized event
    distribution, hierarchical event matching, and duplicate detection.

    Key features:
        - Priority-based observer notification (high to low)
        - Hierarchical event matching (e.g., ``test.start`` matches ``test``)
        - Content-based event deduplication: only an exact copy is dropped
        - Scoped observers with automatic lifecycle cleanup
        - Thread-safe with RLock synchronization

    Observer categories:
        - Global: receive all events regardless of type
        - Type-specific: subscribe to specific event types or hierarchies
        - Scoped: temporary observers with automatic cleanup

    Example:
        >>> event_manager = EventManager.get_instance()
        >>> event_manager.register_observer(observer, ['test.start'], priority=10)
        >>> event_manager.notify(event)
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        """Ensure only one instance of EventManager exists (singleton pattern)."""
        if EventManager._instance is None:
            with EventManager._lock:
                if EventManager._instance is None:
                    EventManager._instance = super().__new__(cls)
                    EventManager._instance._initialized = False
        return EventManager._instance

    def __init__(self):
        """Initialize a new EventManager."""
        if EventManager._instance is not None and EventManager._instance._initialized:
            return
        # Prevent re-initialization of the singleton
        # Map of event types to prioritized observers
        self.observers: Dict[str, List[Tuple[int, IObserver]]] = defaultdict(list)
        # Global observers receive all events
        self.global_observers: List[Tuple[int, IObserver]] = []
        # Track recent events for debugging
        self.event_history: List[Tuple[datetime, BaseEvent]] = []
        self.max_history_size = 1000
        # Performance metrics
        self.metrics = {"processed": 0, "errors": 0, "by_type": {}}
        # Duplicate event detection
        self.seen_event_signatures: Set[str] = set()
        self.max_signature_cache_size = 10000
        # Thread safety
        self._lock = threading.RLock()

        # Observer scope and duplicate tracking
        self._observer_registry: Dict[str, Tuple[IObserver, str]] = (
            {}
        )  # observer_id -> (observer, scope)
        self._scoped_observers: Dict[str, Set[str]] = defaultdict(
            set
        )  # scope -> set of observer_ids

        self._initialized = True
        self.logger.info("EventManager singleton initialized")

    @classmethod
    def get_instance(cls):
        """Get the singleton instance of EventManager."""
        if EventManager._instance is None:
            EventManager._instance = cls()
        return EventManager._instance

    @classmethod
    def reset_instance(cls):
        """Reset the singleton instance (mainly for testing)."""
        with EventManager._lock:
            if EventManager._instance:
                EventManager._instance._initialized = False
            EventManager._instance = None

    def _get_event_type_safely(self, event: BaseEvent) -> str:
        """Safely extract event type from BaseEvent.

        Args:
            event: BaseEvent instance

        Returns:
            str: The event type
        """
        if hasattr(event, "get_type") and callable(getattr(event, "get_type")):
            return event.get_type()
        # This should not happen with properly constructed BaseEvent instances
        self.logger.error(f"Event {event.__class__.__name__} missing get_type() method")
        return f"{event.__class__.__name__}.unknown"

    @staticmethod
    def _priority_of(observer: IObserver, priority: Optional[int]) -> int:
        """Return the priority given, else the observer's own ``get_priority()``.

        Args:
            observer: The observer being registered.
            priority: The priority the caller gave, or None.

        Returns:
            ``priority`` when it is not None; else what ``observer.get_priority()``
            returns when that is an integer; else 0.
        """
        if priority is not None:
            return priority
        get_priority = getattr(observer, "get_priority", None)
        own_priority = get_priority() if callable(get_priority) else None
        if isinstance(own_priority, int) and not isinstance(own_priority, bool):
            return own_priority
        return 0

    def register_observer(
        self,
        observer: IObserver,
        event_types: List[str] = None,
        priority: Optional[int] = None,
    ):
        """Register an observer for specific event types with priority.

        Higher priority (larger number) observers are notified first.

        Args:
            observer: The observer instance to register
            event_types: List of event types to subscribe to, or None for all events
            priority: Notification priority; None takes the observer's own
                ``get_priority()`` when it returns an integer, else 0
        """
        # Safety check for None observer
        if observer is None:
            self.logger.error("Cannot register None observer, skipping registration")
            return

        priority = self._priority_of(observer, priority)
        with self._lock:
            if event_types:
                for event_type in event_types:
                    # Check if this observer is already registered for this event type
                    existing_observers = [obs for _, obs in self.observers[event_type]]
                    if observer not in existing_observers:
                        self.observers[event_type].append((priority, observer))
                        # Sort by priority (highest first)
                        self.observers[event_type].sort(
                            key=lambda x: x[0], reverse=True
                        )
                        self.logger.debug(
                            "Registered observer '%s' for event type '%s' with priority %d",
                            observer.__class__.__name__,
                            event_type,
                            priority,
                        )
                    else:
                        self.logger.debug(
                            "Observer '%s' already registered for event type '%s', skipping duplicate",
                            observer.__class__.__name__,
                            event_type,
                        )
            else:
                # Check if this observer is already registered as global observer
                existing_global_observers = [obs for _, obs in self.global_observers]
                if observer not in existing_global_observers:
                    self.global_observers.append((priority, observer))
                    # Sort by priority (highest first)
                    self.global_observers.sort(key=lambda x: x[0], reverse=True)
                    self.logger.debug(
                        "Registered observer '%s' as global observer with priority %d",
                        observer.__class__.__name__,
                        priority,
                    )
                else:
                    self.logger.debug(
                        "Observer '%s' already registered as global observer, skipping duplicate",
                        observer.__class__.__name__,
                    )

    def register_observer_once(
        self,
        observer: IObserver,
        observer_id: str,
        scope: str = "global",
        event_types: List[str] = None,
        priority: Optional[int] = None,
    ):
        """Register an observer only if not already registered, with scope tracking.

        Args:
            observer: The observer instance to register
            observer_id: Unique identifier for this observer
            scope: Scope of the observer (e.g., 'global', 'test', 'experiment')
            event_types: List of event types to subscribe to, or None for all events
            priority: Notification priority; None takes the observer's own
                ``get_priority()`` when it returns an integer, else 0
        """
        with self._lock:
            # Check if observer already exists
            if observer_id in self._observer_registry:
                existing_observer, existing_scope = self._observer_registry[observer_id]
                self.logger.debug(
                    "Observer '%s' with ID '%s' already registered in scope '%s', skipping duplicate",
                    (
                        existing_observer.__class__.__name__
                        if existing_observer
                        else "None"
                    ),
                    observer_id,
                    existing_scope,
                )
                return existing_observer

            # Safety check for None observer
            if observer is None:
                self.logger.error(
                    "Cannot register None observer with ID '%s', skipping registration",
                    observer_id,
                )
                return None

            self.register_observer(observer, event_types, priority)

            # Track in registry
            self._observer_registry[observer_id] = (observer, scope)
            self._scoped_observers[scope].add(observer_id)

            self.logger.debug(
                "Registered observer '%s' with ID '%s' in scope '%s'",
                observer.__class__.__name__,
                observer_id,
                scope,
            )

            return observer

    def unregister_observer(self, observer: IObserver, event_types: List[str] = None):
        """Unregister an observer from specific or all event types.

        Only the instance given is removed: another one equal to it stays.

        Args:
            observer: The observer instance to unregister
            event_types: List of event types to unsubscribe from, or None for all
        """
        with self._lock:
            if event_types:
                self._unregister_from_specific_types(observer, event_types)
            else:
                self._unregister_from_all_types(observer)

    def _unregister_from_specific_types(
        self, observer: IObserver, event_types: List[str]
    ):
        """Helper to unregister observer from specific event types."""
        for event_type in event_types:
            self.observers[event_type] = [
                (p, o) for p, o in self.observers[event_type] if o is not observer
            ]
            self.logger.debug(
                "Unregistered observer '%s' from event type '%s'",
                observer.__class__.__name__,
                event_type,
            )

    def _unregister_from_all_types(self, observer: IObserver):
        """Helper to unregister observer from all event types."""
        self._drop_by_identity(observer)
        self.logger.debug(
            "Unregistered observer '%s' from all event types",
            observer.__class__.__name__,
        )

    def _is_content_duplicate(self, event: BaseEvent) -> bool:
        """Check if this event is a content-based duplicate using UUID signatures.

        Args:
            event: Event to check for duplication

        Returns:
            bool: True if event content signature was already seen
        """
        # Check if event has content signature for duplicate detection
        content_signature = getattr(event, "content_signature", None)
        if not content_signature:
            # No content signature available, can't do content-based detection
            return False

        with self._lock:
            # Check if we've seen this content signature before
            if content_signature in self.seen_event_signatures:
                self.logger.debug(
                    f"Content duplicate detected for signature: {content_signature}"
                )
                return True

            self.seen_event_signatures.add(content_signature)

            # Prevent unbounded growth of signature cache
            if len(self.seen_event_signatures) > self.max_signature_cache_size:
                # Remove oldest 20% of signatures (simple FIFO approximation)
                signatures_to_remove = list(self.seen_event_signatures)[
                    : int(self.max_signature_cache_size * 0.2)
                ]
                for sig in signatures_to_remove:
                    self.seen_event_signatures.discard(sig)
                self.logger.debug(
                    f"Cleaned up {len(signatures_to_remove)} old event signatures"
                )

            return False

    def clear_signature_cache(self):
        """Clear the duplicate cache: the content signatures seen so far.

        The experiment manager calls this when an experiment starts and after each
        test, so an event is never dropped as a repeat of an event that an earlier
        test or experiment sent, however soon after it comes.
        """
        with self._lock:
            self.seen_event_signatures.clear()
            self.logger.debug("Cleared the event duplicate cache")

    def cleanup_none_observers(self):
        """Remove any None observers from all observer lists."""
        with self._lock:
            cleaned_count = 0

            # Clean specific event type observers
            for event_type in list(self.observers.keys()):
                original_count = len(self.observers[event_type])
                self.observers[event_type] = [
                    (priority, observer)
                    for priority, observer in self.observers[event_type]
                    if observer is not None
                ]
                removed_count = original_count - len(self.observers[event_type])
                if removed_count > 0:
                    cleaned_count += removed_count
                    self.logger.info(
                        "Removed %d None observers from event type '%s'",
                        removed_count,
                        event_type,
                    )

            # Clean global observers
            original_global_count = len(self.global_observers)
            self.global_observers = [
                (priority, observer)
                for priority, observer in self.global_observers
                if observer is not None
            ]
            global_removed = original_global_count - len(self.global_observers)
            if global_removed > 0:
                cleaned_count += global_removed
                self.logger.info(
                    "Removed %d observers from global observers", global_removed
                )

            if cleaned_count > 0:
                self.logger.info("Cleaned up %d None observers total", cleaned_count)

            return cleaned_count

    def notify(self, event: BaseEvent) -> bool:
        """Notify all relevant observers about an event.

        Args:
            event: BaseEvent to publish

        Returns:
            bool: True if the event was successfully published
        """
        # Drop an exact copy of an event already sent; an event that differs in
        # a data value is delivered, however soon after the other it comes.
        # Top-level values are compared by their text, and a top-level
        # ``timestamp`` key is not compared
        if self._is_content_duplicate(event):
            self.logger.debug(
                "Content-based duplicate event detected, skipping: %s", event
            )
            return True

        if not self._validate_event(event):
            return False

        self._record_event(event)

        # Get and notify matching observers
        event_type = self._get_event_type_safely(event)
        matching_observers = self._get_matching_observers(event_type)
        self._notify_observers(matching_observers, event, event_type)

        return True

    def _validate_event(self, event: BaseEvent) -> bool:
        """Validate the event if it has a validate method."""
        if (
            hasattr(event, "validate")
            and callable(getattr(event, "validate"))
            and not event.validate()
        ):
            event_type = self._get_event_type_safely(event)
            event_data = getattr(event, "data", {})
            self.logger.error("Invalid event data for %s: %s", event_type, event_data)
            return False
        return True

    def _record_event(self, event: BaseEvent):
        """Record event in history and update metrics."""
        with self._lock:
            self.event_history.append((datetime.now(), event))
            if len(self.event_history) > self.max_history_size:
                self.event_history.pop(0)
            self.metrics["processed"] += 1
            event_type = self._get_event_type_safely(event)
            self.metrics["by_type"][event_type] = (
                self.metrics["by_type"].get(event_type, 0) + 1
            )
        self.logger.debug("Publishing event: %s", event)

    def _get_matching_observers(self, event_type: str) -> List[Tuple[int, IObserver]]:
        """Get all observers that should be notified for this event type."""
        with self._lock:
            matching_observers = []

            # Add specific observers for this event type
            matching_observers.extend(self.observers.get(event_type, []))

            # Add observers for parent event types
            parts = event_type.split(".")
            for i in range(1, len(parts)):
                parent_type = ".".join(parts[:-i])
                matching_observers.extend(self.observers.get(parent_type, []))

            # Add global observers
            matching_observers.extend(self.global_observers)

            # Remove duplicates while preserving highest priority and filter None observers
            observer_priorities = {}
            for priority, observer in matching_observers:
                # Skip None observers with warning
                if observer is None:
                    self.logger.warning(
                        "Found None observer in observer list for event '%s', filtering out",
                        event_type,
                    )
                    continue

                if (
                    observer not in observer_priorities
                    or priority > observer_priorities[observer]
                ):
                    observer_priorities[observer] = priority

            # Reconstruct list with highest priorities (None observers already filtered)
            matching_observers = [
                (priority, observer)
                for observer, priority in observer_priorities.items()
            ]

            # Sort by priority (highest first)
            matching_observers.sort(key=lambda x: x[0], reverse=True)

            return matching_observers

    def _notify_observers(
        self, observers: List[Tuple[int, IObserver]], event: BaseEvent, event_type: str
    ):
        """Notify all matching observers about the event."""
        for priority, observer in observers:
            # Safety check for None observers
            if observer is None:
                self.logger.error(
                    "Found None observer in observer list for event '%s', skipping",
                    event_type,
                )
                continue

            try:
                if hasattr(observer, "is_interested") and callable(
                    getattr(observer, "is_interested")
                ):
                    if not observer.is_interested(event_type):
                        continue

                observer.on_event(event)

            except Exception as e:
                self.logger.error(
                    "Observer '%s' raised while handling event '%s': %s",
                    observer.__class__.__name__ if observer else "None",
                    event_type,
                    str(e),
                    exc_info=True,
                )
                self.metrics["errors"] += 1

    def get_event_history(
        self, event_type: str = None, limit: int = None
    ) -> List[Tuple[datetime, BaseEvent]]:
        """Get recent events, optionally filtered by type.

        Args:
            event_type: Type of events to retrieve, or None for all
            limit: Maximum number of events to return, or None for all available

        Returns:
            List of (timestamp, event) tuples
        """
        limit = limit or self.max_history_size
        with self._lock:
            if event_type:
                filtered = [
                    (t, e)
                    for t, e in self.event_history
                    if self._get_event_type_safely(e) == event_type
                ]
                return filtered[-limit:]
            return self.event_history[-limit:]

    def get_metrics(self) -> Dict[str, Any]:
        """Get event processing metrics.

        Returns:
            dict: Event processing metrics
        """
        return self.metrics

    def cleanup_scoped_observers(self, scope: str):
        """Remove all observers from a specific scope.

        An observer that an id in another scope still holds keeps all its
        subscriptions, until the last scope that holds it is cleaned up. An id
        holds its observer until a scope cleanup removes that id, also after a
        direct ``unregister_observer``. An id that is registered in another scope
        by the time the cleanup reaches it stays there.

        An observer whose unregistering raises is dropped all the same, unless an
        id in another scope holds it by then, and keeps no other one. One warning
        names each such observer's id with its error's type and text. A cleanup
        that ends normally then logs how many ids it took out of the scope, those
        of observers that stay subscribed included.

        An interrupt during the removal leaves the scope empty too, and goes on to
        the caller after that warning, without the count, even when logging the
        warning raises. One that falls before the removal or in its last step can
        leave part of the scope, which the next cleanup of that scope removes.

        Args:
            scope: The scope to clean up (e.g., 'test', 'experiment')
        """
        with self._lock:
            if scope not in self._scoped_observers:
                self.logger.debug("No observers found in scope '%s' to clean up", scope)
                return

            observer_ids_to_remove = list(self._scoped_observers[scope])
            removed_count = 0
            # The text, not the exception: its traceback refers to this frame,
            # and would keep the dropped observers alive until a garbage collection
            failures: Dict[str, str] = {}
            loop_ended = False

            try:
                for observer_id in observer_ids_to_remove:
                    observer = self._observer_in_scope(observer_id, scope)
                    if observer is None:
                        continue

                    # Unregister from all event types and global observers
                    if not self._held_in_another_scope(observer, scope):
                        try:
                            self.unregister_observer(observer)
                        except Exception as unregister_error:
                            failures[observer_id] = self._name_error(unregister_error)
                            self.logger.debug(
                                "Unregistering observer '%s' with ID '%s' raised",
                                observer.__class__.__name__,
                                observer_id,
                                exc_info=True,
                            )
                            # Asked again: the call that raised may have
                            # registered it in another scope
                            if not self._held_in_another_scope(observer, scope):
                                self._drop_by_identity(observer)

                    # Remove from registry, unless the call above cleaned up this
                    # scope itself
                    if self._observer_in_scope(observer_id, scope) is None:
                        continue
                    del self._observer_registry[observer_id]
                    removed_count += 1

                    self.logger.debug(
                        "Removed observer '%s' with ID '%s' from scope '%s'",
                        observer.__class__.__name__,
                        observer_id,
                        scope,
                    )
                loop_ended = True
            finally:
                # What the loop did not reach: an interrupt, or an error outside the
                # guard above, stopped it
                for observer_id in observer_ids_to_remove:
                    observer = self._observer_in_scope(observer_id, scope)
                    if observer is not None:
                        if not self._held_in_another_scope(observer, scope):
                            self._drop_by_identity(observer)
                        del self._observer_registry[observer_id]

                # Clear the scope, unless a call above did
                self._scoped_observers.pop(scope, None)

                if failures:
                    try:
                        self.logger.warning(
                            "Unregistering %d observers from scope '%s' raised; their "
                            "ids were removed all the same: %s",
                            len(failures),
                            scope,
                            ", ".join(
                                f"{observer_id} ({error})"
                                for observer_id, error in sorted(failures.items())
                            ),
                        )
                    except Exception:
                        # What stopped the loop goes on to the caller, not this error
                        if loop_ended:
                            raise

            self.logger.info(
                "Cleaned up %d observers from scope '%s'", removed_count, scope
            )

    def remove_from_scope(self, observers: List[IObserver], scope: str):
        """Remove some observers of a scope, and leave its other ones.

        Each one loses all its subscriptions, and every id that holds it in this
        scope is dropped. Only the instances given are removed: another one equal
        to one of them stays, and so does an id in another scope.

        Args:
            observers: The observer instances to remove
            scope: The scope to drop their ids from (e.g., 'experiment')
        """
        with self._lock:
            for observer in observers:
                self._drop_by_identity(observer)
            for observer_id, (held, held_scope) in list(
                self._observer_registry.items()
            ):
                if held_scope == scope and any(held is o for o in observers):
                    del self._observer_registry[observer_id]
                    self._scoped_observers[scope].discard(observer_id)
            if not self._scoped_observers.get(scope):
                self._scoped_observers.pop(scope, None)
            self.logger.debug(
                "Removed the subscriptions of %d observers and their ids in scope '%s'",
                len(observers),
                scope,
            )

    def _drop_by_identity(self, observer: IObserver):
        """Drop an observer from every list, without comparing or logging.

        ``unregister_observer`` drops an observer from all event types with it, and
        ``remove_from_scope`` each one it removes. A scope cleanup also calls it
        itself, for an observer whose unregistering raised and for each one that it
        did not reach, because an interrupt or another error stopped it.
        """
        self.global_observers = [
            (p, o) for p, o in self.global_observers if o is not observer
        ]
        for event_type in self.observers:
            self.observers[event_type] = [
                (p, o) for p, o in self.observers[event_type] if o is not observer
            ]

    def _observer_in_scope(self, observer_id: str, scope: str) -> Optional[IObserver]:
        """Return the observer registered under an id, or None if not in this scope."""
        observer, held_scope = self._observer_registry.get(observer_id, (None, None))
        return observer if held_scope == scope else None

    def _held_in_another_scope(self, observer: IObserver, scope: str) -> bool:
        """Return whether an id in a scope other than this one holds the same object."""
        return any(
            held is observer and held_scope != scope
            for held, held_scope in self._observer_registry.values()
        )

    def _name_error(self, error: Exception) -> str:
        """Return ``<type>: <text>``, or the type alone without a printable text."""
        name = type(error).__name__
        try:
            text = str(error)
        except Exception:
            self.logger.debug(
                "The text of a %s cannot be built; naming it by its type",
                name,
                exc_info=True,
            )
            text = ""
        return f"{name}: {text}" if text else name

    def get_scoped_observer_count(self, scope: str = None) -> Dict[str, int]:
        """Get count of observers by scope.

        Args:
            scope: Specific scope to count, or None for all scopes

        Returns:
            Dict mapping scope names to observer counts
        """
        with self._lock:
            if scope:
                return {scope: len(self._scoped_observers.get(scope, set()))}
            else:
                return {
                    s: len(obs_set) for s, obs_set in self._scoped_observers.items()
                }

    def has_observer(self, observer_id: str) -> bool:
        """Check if an observer with the given ID is already registered.

        Args:
            observer_id: Unique identifier for the observer

        Returns:
            bool: True if observer exists, False otherwise
        """
        with self._lock:
            return observer_id in self._observer_registry

    def get_registered_observer(
        self, observer_id: str
    ) -> Optional[Tuple[IObserver, str]]:
        """Get a registered observer by its ID.

        Args:
            observer_id: Unique identifier for the observer

        Returns:
            tuple: (observer, scope) if found, None otherwise
        """
        with self._lock:
            return self._observer_registry.get(observer_id, None)

    def get_observer_by_type(
        self, observer_type: Type[IObserver]
    ) -> Optional[IObserver]:
        """Find and return an observer by its type/class.

        This method searches both global and event-specific observers for
        an instance that matches the provided type. This is useful for getting
        access to specialized observers like the ExperimentObserver.

        Args:
            observer_type: The class/type of observer to find

        Returns:
            Observer instance matching the type or None if not found
        """
        with self._lock:
            # First check global observers
            for _, observer in self.global_observers:
                if isinstance(observer, observer_type):
                    return observer

            # Then check event-specific observers
            for _, observers in self.observers.items():
                for _, observer in observers:
                    if isinstance(observer, observer_type):
                        return observer

        return None


# Convenience function for easy importing
def get_event_manager() -> EventManager:
    """Get the EventManager singleton instance.

    This is a module-level convenience function that provides easy access
    to the EventManager singleton without needing to import the class.

    Returns:
        EventManager: The singleton instance

    Example:
        from panther.core.observer.management.event_manager import get_event_manager
        event_manager = get_event_manager()
    """
    return EventManager.get_instance()
