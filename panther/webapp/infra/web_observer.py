"""WebObserver -- event bridge between PANTHER's observer subsystem and the NiceGUI UI.

This module implements the observer-pattern adapter that connects
PANTHER's internal event bus to the web frontend.  During an experiment
run, every lifecycle event (experiment started, test completed, service
crashed, etc.) flows through the core EventManager (PANTHER's global
publish-subscribe hub) and arrives at this observer's ``on_event``
method.  WebObserver then fans the event out to zero or more
*subscriber callbacks* registered by UI components.

Design highlights:

Subscription model:
    Subscribers register via ``subscribe()`` and receive a ``Subscription``
    handle.  Each subscription may carry optional filters -- event-type
    prefixes (e.g. ``{"test", "experiment"}``), an importance threshold
    (``EventImportance.HIGH``), or an arbitrary predicate function.  Only
    events that pass **all** active filters are delivered.

Event batching:
    During long-running experiments, high-frequency events (step progress,
    metrics collected) can overwhelm the UI.  ``enable_batching()``
    switches the observer into buffered mode: events for *batched*
    subscribers accumulate in an internal buffer and are flushed by the
    caller every ``batch_interval_ms`` (typically via an ``app.timer``).  Events
    classified as ``CRITICAL`` by the ``EventSummarizer`` always bypass
    the buffer and are delivered immediately.  Subscribers may opt out of
    batching by passing ``batched=False`` to ``subscribe()``.

Thread safety:
    Events arrive from a background thread (``asyncio.to_thread`` in
    ``ExperimentService``).  The subscriber list is snapshot-copied
    (``list(self._subscriptions)``) before iteration, and the batch
    buffer is guarded by a ``threading.Lock``.

State persistence:
    ``save_state()`` / ``restore_state()`` serialise the inherited
    ``gui_state`` dict (event counters, last-event timestamps) to and
    from NiceGUI's ``app.storage.general``.

Event types and importance levels:
    Event types are dot-delimited strings (e.g. ``"experiment.started"``,
    ``"test.completed"``, ``"service.crashed"``).  Importance levels are
    defined by ``EventImportance`` (LOW, MEDIUM, HIGH, CRITICAL) and
    mapped in ``EventSummarizer.IMPORTANT_EVENT_TYPES``.
"""

import json
import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Set

from panther.core.events.base.event_base import BaseEvent
from panther.core.events.event_summarizer import EventImportance, EventSummarizer
from panther.core.observer.base.observer_interface import IObserver

logger = logging.getLogger(__name__)


@dataclass
class Subscription:
    """A subscriber registration with optional per-subscriber filters.

    Each ``Subscription`` represents a single registered callback together
    with zero or more filter criteria that restrict which events are
    delivered to it.  Filters are combined with AND semantics: an event
    must pass *all* active filters to be delivered.

    Attributes:
        callback: Function invoked with each matching ``BaseEvent``.
        event_types: Optional set of event-type prefixes.  When set, only
            events whose ``get_type()`` return value starts with one of
            these strings are delivered (e.g. ``{"experiment", "test"}``
            matches ``"experiment.started"`` and ``"test.completed"``).
        importance_threshold: Optional minimum importance level.  Events
            below this level (as classified by ``EventSummarizer``) are
            filtered out.  Importance levels are ``LOW``, ``MEDIUM``,
            ``HIGH``, and ``CRITICAL``.
        predicate: Optional arbitrary filter function.  Must accept a
            ``BaseEvent`` and return ``True`` for the event to be
            delivered.  Exceptions in the predicate are caught and
            treated as ``False``.
        batched: Whether this subscriber participates in event batching.
            When ``True`` (the default) and batching is enabled, events
            accumulate in a buffer and are flushed periodically.  Set to
            ``False`` to always receive events immediately regardless of
            the batching state.
    """

    callback: Callable[[BaseEvent], None]
    event_types: Optional[Set[str]] = None
    importance_threshold: Optional[EventImportance] = None
    predicate: Optional[Callable[[BaseEvent], bool]] = None
    batched: bool = True
    consecutive_failures: int = 0


class WebObserver(IObserver):
    """Event bridge that adapts PANTHER's observer subsystem for NiceGUI.

    Maintains an ``event_history`` ring buffer of up to 1000 events and a
    ``gui_state`` dict of per-event-type counters and timestamps, plus:

    - **Subscriber dispatch** -- UI components register callbacks via
      ``subscribe()`` and receive ``BaseEvent`` objects that match their
      filter criteria.
    - **Per-subscriber filtering** -- each ``Subscription`` can restrict
      delivery by event-type prefix, importance threshold, or an arbitrary
      predicate function.
    - **Event batching** -- when enabled, non-critical events for batched
      subscribers are buffered and flushed at a caller-controlled interval,
      reducing UI update frequency during high-throughput phases.  Events
      classified as ``CRITICAL`` always bypass the buffer.
    - **State persistence** -- ``save_state`` / ``restore_state`` serialise
      the ``gui_state`` dict for storage in NiceGUI's
      ``app.storage.general``.

    The event flow is:
        ``EventManager.notify`` -> ``WebObserver.on_event`` ->
        ``_update_gui_state`` -> ``_dispatch_to_subscribers``

    Thread safety:
        Events arrive from a background thread (the experiment runner in
        ``ExperimentService``).  Under ``self._batch_lock``, the subscriber
        list is snapshot-copied, then iterated outside the lock.  The batch
        buffer is also protected by ``self._batch_lock``.  Event history
        and gui_state are protected by ``self._state_lock``.

    Attributes:
        event_history: Ring buffer of recent events.
        gui_state: Per-event-type counters and timestamps.
        _subscriptions: List of active ``Subscription`` registrations.
        _batch_buffer: Events waiting to be flushed to batched subscribers.
        _batching_enabled: Whether batching mode is currently active.
        batch_interval_ms: Flush interval, in milliseconds, set by
            ``enable_batching``; the caller's flush timer reads it.
        _batch_lock: Lock protecting ``_batch_buffer`` and ``_subscriptions``.

    Example::

        observer = WebObserver()
        sub = observer.subscribe(
            my_callback,
            event_types={"test", "experiment"},
            importance=EventImportance.HIGH,
        )
        # ... later ...
        observer.unsubscribe(sub)
    """

    def __init__(self):
        """Initialise the observer with an empty subscriber list and batching disabled."""
        self.logger = logging.getLogger(f"{self.__class__.__name__}")
        self._state_lock = threading.RLock()
        self.event_history: List[BaseEvent] = []
        self.max_history = 1000
        self.gui_state: Dict[str, Any] = {}
        self._subscriptions: List[Subscription] = []
        # Batching state
        self._batch_buffer: List[BaseEvent] = []
        self._batching_enabled: bool = False
        self.batch_interval_ms: int = 500
        self._batch_lock = threading.Lock()

    # ── Event handling (inlined from former GUIObserver) ─────────────

    def on_event(self, event: BaseEvent):
        """Handle an event by updating state and dispatching to subscribers (thread-safe)."""
        self.logger.debug(f"GUI received event: {event.get_type()}")

        with self._state_lock:
            # Store event in history
            self.event_history.append(event)
            if len(self.event_history) > self.max_history:
                self.event_history = self.event_history[-self.max_history :]

            # Update GUI state based on event type
            self._update_gui_state(event)

        # Dispatch to subscribers (outside lock to avoid holding lock during callbacks)
        self._dispatch_to_subscribers(event)

    def _update_gui_state(self, event: BaseEvent):
        """Update internal GUI state based on the event."""
        event_type = event.get_type()
        self.gui_state[f"last_{event_type}"] = event.timestamp
        self.gui_state["last_event"] = event

        # Update counters
        counter_key = f"{event_type}_count"
        self.gui_state[counter_key] = self.gui_state.get(counter_key, 0) + 1

    def get_event_history(
        self, event_type: str = None, limit: int = None
    ) -> List[BaseEvent]:
        """Get the event history, optionally filtered by event type (thread-safe)."""
        with self._state_lock:
            events = list(self.event_history)
        if event_type:
            events = [e for e in events if e.get_type() == event_type]
        if limit:
            events = events[-limit:]
        return events

    def get_gui_state(self) -> Dict[str, Any]:
        """Get the current GUI state (thread-safe)."""
        with self._state_lock:
            return self.gui_state.copy()

    # ── Filtering helpers ─────────────────────────────────────────────

    @staticmethod
    def _matches_subscription(event: BaseEvent, sub: Subscription) -> bool:
        """Return True if *event* passes all filter criteria on *sub*."""
        event_type = event.get_type()

        # Event type prefix filter
        if sub.event_types is not None:
            if not any(event_type.startswith(prefix) for prefix in sub.event_types):
                return False

        # Importance threshold filter
        if sub.importance_threshold is not None:
            importance = EventSummarizer.IMPORTANT_EVENT_TYPES.get(
                event_type, EventImportance.MEDIUM
            )
            if importance.value < sub.importance_threshold.value:
                return False

        # Custom predicate filter
        if sub.predicate is not None:
            try:
                if not sub.predicate(event):
                    return False
            except Exception:
                logger.warning("Subscription predicate raised", exc_info=True)
                return False

        return True

    # ── Subscribe / Unsubscribe ───────────────────────────────────────

    def subscribe(
        self,
        callback: Callable[[BaseEvent], None],
        *,
        event_types: Optional[Set[str]] = None,
        importance: Optional[EventImportance] = None,
        predicate: Optional[Callable[[BaseEvent], bool]] = None,
        batched: bool = True,
    ) -> Subscription:
        """Register a subscriber callback with optional filter criteria.

        All filter parameters are optional and are combined with AND
        semantics: an event must satisfy every specified filter to be
        delivered.  With no filters, the subscriber receives all events.

        Args:
            callback: Function to invoke with each matching ``BaseEvent``.
                Called from the background experiment thread when events
                arrive, so it must be thread-safe.
            event_types: Set of event-type prefix strings.  Only events
                whose ``get_type()`` starts with one of these prefixes are
                delivered (e.g. ``{"test"}`` matches ``"test.started"``
                and ``"test.completed"``).
            importance: Minimum ``EventImportance`` threshold.  Events
                classified below this level by ``EventSummarizer`` are
                dropped.  Levels: ``LOW``, ``MEDIUM``, ``HIGH``,
                ``CRITICAL``.
            predicate: Arbitrary filter function accepting a ``BaseEvent``
                and returning a bool.  Exceptions are caught and treated
                as ``False``.
            batched: If ``True`` (default), the subscriber participates
                in event batching when enabled.  If ``False``, events are
                always delivered immediately.

        Returns:
            A ``Subscription`` handle that can be passed to
            ``unsubscribe()`` to remove this registration.
        """
        sub = Subscription(
            callback=callback,
            event_types=event_types,
            importance_threshold=importance,
            predicate=predicate,
            batched=batched,
        )
        with self._batch_lock:
            self._subscriptions.append(sub)
        return sub

    def unsubscribe(self, subscription: Subscription):
        """Remove the subscriber registered under a ``Subscription`` handle.

        Takes only the handle that ``subscribe()`` returned and removes
        that very registration, by identity: another registration of the
        same callback and filters stays.  No error is raised if that
        subscription is no longer registered, so a handle may be removed
        twice.

        Args:
            subscription: The ``Subscription`` handle to remove.

        Raises:
            TypeError: If *subscription* is not a ``Subscription`` (for
                example the raw callback it was registered with).
        """
        if not isinstance(subscription, Subscription):
            raise TypeError(
                "unsubscribe() takes the Subscription that subscribe() returned, "
                f"not {type(subscription).__name__}"
            )
        with self._batch_lock:
            # Not list.remove: Subscription compares by value, so remove would
            # take the first equal registration rather than this handle.
            for index, registered in enumerate(self._subscriptions):
                if registered is subscription:
                    del self._subscriptions[index]
                    break

    # ── Dispatch ──────────────────────────────────────────────────────

    def _dispatch_to_subscribers(self, event: BaseEvent):
        """Dispatch an event to all matching subscribers.

        Called by ``on_event`` after the event has been recorded in the
        history and gui_state.

        Dispatch behaviour depends on batching state:

        - **Batching disabled** -- all matching subscribers receive the
          event immediately.
        - **Batching enabled** -- unbatched subscribers and CRITICAL events
          are delivered immediately.  Other events for batched subscribers
          are appended to ``_batch_buffer`` and delivered later by
          ``_flush_batch``.

        Thread safety is achieved by iterating over a snapshot copy of the
        subscriber list.

        Args:
            event: The ``BaseEvent`` to dispatch.
        """
        event_type = event.get_type()
        is_critical = (
            EventSummarizer.IMPORTANT_EVENT_TYPES.get(event_type)
            == EventImportance.CRITICAL
        )

        with self._batch_lock:
            subs_snapshot = list(self._subscriptions)

        should_buffer = False
        for sub in subs_snapshot:
            if not self._matches_subscription(event, sub):
                continue

            # Decide: immediate delivery or buffer?
            if self._batching_enabled and sub.batched and not is_critical:
                should_buffer = True
                continue  # will be delivered during _flush_batch

            try:
                sub.callback(event)
                sub.consecutive_failures = 0
            except Exception:
                sub.consecutive_failures += 1
                if sub.consecutive_failures >= 10:
                    logger.warning(
                        "Removing subscriber after %d consecutive failures",
                        sub.consecutive_failures,
                    )
                    self.unsubscribe(sub)
                else:
                    logger.warning(
                        "GUI subscriber callback failed for %s",
                        type(event).__name__,
                        exc_info=True,
                    )

        if should_buffer:
            with self._batch_lock:
                self._batch_buffer.append(event)

    def update(self, subject) -> None:
        """Legacy observer interface method -- no-op in this implementation."""
        pass

    # ── Batching ──────────────────────────────────────────────────────

    def enable_batching(self, interval_ms: int = 500):
        """Enable event batching mode.

        When enabled, events destined for batched subscribers are
        accumulated in ``_batch_buffer`` instead of being delivered
        immediately.  The caller is responsible for periodically calling
        ``_flush_batch()`` (e.g. via an ``app.timer``) to deliver the
        buffered events.

        WebObserver itself does **not** create timers, keeping it
        NiceGUI-agnostic.  It stores ``interval_ms`` as
        ``batch_interval_ms``, which sizes the caller's flush timer.

        Args:
            interval_ms: Flush interval in milliseconds, kept as
                ``batch_interval_ms`` for the caller (e.g.
                ``ExperimentService``) to read.

        Raises:
            ValueError: If *interval_ms* is 0 or less; batching is then left
                as it was.
        """
        if interval_ms <= 0:
            raise ValueError(
                "enable_batching() takes a flush interval in milliseconds "
                f"above 0, not {interval_ms!r}"
            )
        self.batch_interval_ms = interval_ms
        self._batching_enabled = True

    def disable_batching(self):
        """Disable batching mode and flush any remaining buffered events.

        After this call, all events are delivered immediately to all
        matching subscribers.
        """
        self._batching_enabled = False
        self._flush_batch()

    def _flush_batch(self):
        """Drain the batch buffer and deliver events to matching batched subscribers."""
        with self._batch_lock:
            events = list(self._batch_buffer)
            self._batch_buffer.clear()

        for event in events:
            with self._batch_lock:
                subs_snapshot = list(self._subscriptions)
            for sub in subs_snapshot:
                if not sub.batched:
                    continue  # already received immediately
                if not self._matches_subscription(event, sub):
                    continue
                try:
                    sub.callback(event)
                    sub.consecutive_failures = 0
                except Exception:
                    sub.consecutive_failures += 1
                    if sub.consecutive_failures >= 10:
                        logger.warning(
                            "Removing subscriber after %d consecutive failures",
                            sub.consecutive_failures,
                        )
                        self.unsubscribe(sub)
                    else:
                        logger.warning(
                            "GUI subscriber callback failed during batch flush for %s",
                            type(event).__name__,
                            exc_info=True,
                        )

    # ── Persistence ───────────────────────────────────────────────────

    def save_state(self) -> dict:
        """Serialise ``gui_state`` to a JSON-compatible dict for persistence.

        Reads the snapshot that ``get_gui_state()`` copies under the state
        lock, so an event arriving meanwhile cannot change the dict being
        read.  ``BaseEvent`` values are converted via ``to_dict()``.  Other
        values are tested for JSON serialisability; non-serialisable values
        are stringified.

        Returns:
            A dict suitable for storage in NiceGUI's
            ``app.storage.general``.
        """
        state: Dict[str, Any] = {}
        for key, value in self.get_gui_state().items():
            if isinstance(value, BaseEvent):
                state[key] = {"__event__": True, **value.to_dict()}
            else:
                try:
                    json.dumps(value)
                    state[key] = value
                except (TypeError, ValueError):
                    state[key] = str(value)
        return state

    def restore_state(self, state: dict):
        """Restore ``gui_state`` from a previously saved dict.

        Args:
            state: A dict previously produced by ``save_state()``.  If
                empty or ``None``, this method is a no-op.
        """
        if not state:
            return
        for key, value in state.items():
            self.gui_state[key] = value
