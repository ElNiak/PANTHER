"""Tests for WebObserver."""

import json
import threading
from unittest.mock import patch

import pytest

from panther.core.events.base.event_base import BaseEvent, EventType
from panther.core.events.event_summarizer import EventImportance
from panther.webapp.infra.web_observer import Subscription, WebObserver


class _TestEvent(BaseEvent):
    """Concrete event for testing."""

    pass


def _make_event(name="test_event", entity_id="e1", data=None, etype=EventType.TEST):
    return _TestEvent(name, etype, entity_id, data or {})


# ── Original tests (backward compat) ─────────────────────────────────


class TestWebObserverSubscription:
    def test_subscribe_and_dispatch(self):
        obs = WebObserver()
        received = []
        obs.subscribe(lambda e: received.append(e))
        event = _make_event()
        obs.on_event(event)
        assert received == [event]

    def test_multiple_subscribers(self):
        obs = WebObserver()
        a, b = [], []
        obs.subscribe(lambda e: a.append(e))
        obs.subscribe(lambda e: b.append(e))
        event = _make_event()
        obs.on_event(event)
        assert len(a) == 1
        assert len(b) == 1

    def test_subscriber_exception_does_not_break_others(self):
        obs = WebObserver()
        received = []

        def bad_cb(e):
            raise RuntimeError("boom")

        obs.subscribe(bad_cb)
        obs.subscribe(lambda e: received.append(e))
        obs.on_event(_make_event())
        assert len(received) == 1


class TestWebObserverEventHistory:
    def test_on_event_records_history(self):
        obs = WebObserver()
        event = _make_event(name="hist", entity_id="h1")
        obs.on_event(event)
        assert event in obs.event_history

    def test_history_bounded(self):
        obs = WebObserver()
        obs.max_history = 5
        for i in range(10):
            obs.on_event(_make_event(entity_id=str(i)))
        assert len(obs.event_history) == 5


class TestWebObserverGUIState:
    def test_gui_state_counters(self):
        obs = WebObserver()
        event = _make_event(name="counter_test")
        obs.on_event(event)
        event_type = event.get_type()
        assert obs.gui_state.get(f"{event_type}_count") == 1
        # Send another with same type but different entity
        obs.on_event(_make_event(name="counter_test", entity_id="e2"))
        assert obs.gui_state.get(f"{event_type}_count") == 2

    def test_last_event_tracked(self):
        obs = WebObserver()
        event = _make_event()
        obs.on_event(event)
        assert obs.gui_state["last_event"] is event


class TestWebObserverConcurrency:
    def test_subscribe_during_dispatch(self):
        """Subscribing during dispatch should not crash (thread-safe copy)."""
        obs = WebObserver()
        late_received = []

        def add_subscriber(e):
            obs.subscribe(lambda ev: late_received.append(ev))

        obs.subscribe(add_subscriber)
        obs.on_event(_make_event())
        # The late subscriber was added during dispatch but should not
        # have received the current event (list was copied before iteration).
        assert late_received == []
        # But it should receive the next one.
        obs.on_event(_make_event(entity_id="e2"))
        assert len(late_received) == 1

    def test_concurrent_on_event_calls(self):
        """Multiple threads calling on_event should not crash."""
        obs = WebObserver()
        received = []
        obs.subscribe(lambda e: received.append(e))
        barrier = threading.Barrier(4)

        def worker(eid):
            barrier.wait()
            obs.on_event(_make_event(entity_id=eid))

        threads = [threading.Thread(target=worker, args=(str(i),)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        # All events should have been dispatched (no crash)
        assert len(received) >= 1


# ── Phase 1: Filtering tests ─────────────────────────────────────────


class TestWebObserverFiltering:
    def test_subscribe_with_event_type_filter(self):
        """Subscriber with event_types only receives matching events."""
        obs = WebObserver()
        received = []
        obs.subscribe(lambda e: received.append(e), event_types={"experiment"})

        # Should match: type is "experiment.started"
        exp_event = _make_event(name="started", etype=EventType.EXPERIMENT)
        obs.on_event(exp_event)

        # Should NOT match: type is "test.test_event"
        test_event = _make_event(name="test_event", etype=EventType.TEST)
        obs.on_event(test_event)

        assert received == [exp_event]

    def test_subscribe_with_importance_filter(self):
        """Subscriber with importance threshold filters low-importance events."""
        obs = WebObserver()
        received = []
        obs.subscribe(lambda e: received.append(e), importance=EventImportance.HIGH)

        # "experiment.completed" is HIGH → should pass
        high_event = _make_event(name="completed", etype=EventType.EXPERIMENT)
        obs.on_event(high_event)

        # "step.progress" is LOW → should be filtered
        low_event = _make_event(name="progress", etype=EventType.STEP)
        obs.on_event(low_event)

        assert received == [high_event]

    def test_subscribe_with_custom_predicate(self):
        """Subscriber with predicate only receives events passing the check."""
        obs = WebObserver()
        received = []
        obs.subscribe(
            lambda e: received.append(e),
            predicate=lambda e: e.entity_id == "target",
        )

        obs.on_event(_make_event(entity_id="target"))
        obs.on_event(_make_event(entity_id="other"))

        assert len(received) == 1
        assert received[0].entity_id == "target"

    def test_subscribe_combined_filters(self):
        """All filters are ANDed together."""
        obs = WebObserver()
        received = []
        obs.subscribe(
            lambda e: received.append(e),
            event_types={"experiment"},
            importance=EventImportance.HIGH,
            predicate=lambda e: e.entity_id == "exp1",
        )

        # Matches all three filters
        good = _make_event(
            name="completed", etype=EventType.EXPERIMENT, entity_id="exp1"
        )
        obs.on_event(good)

        # Wrong event type
        bad_type = _make_event(name="progress", etype=EventType.STEP, entity_id="exp1")
        obs.on_event(bad_type)

        # Wrong entity (predicate fails)
        bad_pred = _make_event(
            name="completed", etype=EventType.EXPERIMENT, entity_id="exp2"
        )
        obs.on_event(bad_pred)

        assert received == [good]

    def test_subscribe_no_filter_backward_compat(self):
        """Plain subscribe() with no filters receives all events."""
        obs = WebObserver()
        received = []
        sub = obs.subscribe(lambda e: received.append(e))

        obs.on_event(_make_event(name="started", etype=EventType.EXPERIMENT))
        obs.on_event(_make_event(name="progress", etype=EventType.STEP))
        obs.on_event(_make_event(name="crashed", etype=EventType.SERVICE))

        assert len(received) == 3
        assert isinstance(sub, Subscription)

    def test_unsubscribe_by_subscription_handle(self):
        """Unsubscribing by Subscription handle removes the subscriber."""
        obs = WebObserver()
        received = []
        sub = obs.subscribe(lambda e: received.append(e))
        obs.unsubscribe(sub)
        obs.on_event(_make_event())
        assert received == []

    def test_a_raw_callback_is_refused(self):
        """Unsubscribing by the raw callback raises and removes nothing."""
        obs = WebObserver()
        received = []

        def cb(e):
            received.append(e)

        obs.subscribe(cb)
        with pytest.raises(TypeError, match="Subscription"):
            obs.unsubscribe(cb)
        obs.on_event(_make_event())
        assert len(received) == 1

    def test_an_unregistered_handle_is_a_no_op(self):
        """Removing a handle that is not registered raises nothing."""
        obs = WebObserver()
        received = []
        sub = obs.subscribe(lambda e: received.append(e))
        obs.unsubscribe(Subscription(callback=lambda e: None))
        obs.unsubscribe(sub)
        obs.unsubscribe(sub)
        obs.on_event(_make_event())
        assert received == []

    def test_unsubscribe_removes_that_handle_not_an_equal_one(self):
        """Of two equal registrations, unsubscribing one leaves the other."""
        obs = WebObserver()
        received = []
        obs.subscribe(received.append, event_types={"test"})
        second = obs.subscribe(received.append, event_types={"test"})
        obs.unsubscribe(second)
        obs.unsubscribe(second)
        obs.on_event(_make_event())
        assert len(received) == 1

    def test_unsubscribe_removes_the_handle_it_is_given(self):
        """Of two equal but distinguishable registrations, the given one goes."""
        received = []

        class Named:
            """A callback equal to every other one, which records its name."""

            def __init__(self, name):
                self.name = name

            def __eq__(self, other):
                return True

            def __hash__(self):
                return 0

            def __call__(self, event):
                received.append(self.name)

        obs = WebObserver()
        first = obs.subscribe(Named("first"), event_types={"test"})
        second = obs.subscribe(Named("second"), event_types={"test"})
        assert first == second
        assert first is not second

        obs.unsubscribe(second)
        obs.on_event(_make_event())

        assert received == ["first"]

    def test_an_equal_but_unregistered_handle_removes_nothing(self):
        """A handle equal to a registered one, but never registered, is a no-op."""
        obs = WebObserver()
        received = []
        obs.subscribe(received.append)
        obs.unsubscribe(Subscription(callback=received.append))
        obs.on_event(_make_event())
        assert len(received) == 1


# ── Phase 2: Batching tests ──────────────────────────────────────────


class TestWebObserverBatching:
    def test_the_batch_interval_is_kept(self):
        """enable_batching() keeps its interval for the caller's flush timer."""
        obs = WebObserver()
        assert obs.batch_interval_ms == 500
        obs.enable_batching(250)
        assert obs.batch_interval_ms == 250

    @pytest.mark.parametrize("interval_ms", [0, -500])
    def test_an_interval_of_zero_or_less_is_refused(self, interval_ms):
        """enable_batching() refuses an interval <= 0 and leaves batching off."""
        obs = WebObserver()
        received = []
        obs.subscribe(received.append)
        with pytest.raises(ValueError, match=rf"not {interval_ms}\b"):
            obs.enable_batching(interval_ms)
        assert obs.batch_interval_ms == 500
        obs.on_event(_make_event(name="progress", etype=EventType.STEP))
        assert len(received) == 1

    def test_batching_accumulates_events(self):
        """Events are buffered when batching is enabled."""
        obs = WebObserver()
        received = []
        obs.subscribe(lambda e: received.append(e))
        obs.enable_batching(500)

        obs.on_event(_make_event(name="progress", etype=EventType.STEP))
        obs.on_event(_make_event(name="progress", etype=EventType.STEP, entity_id="e2"))

        # Not yet delivered
        assert len(received) == 0

    def test_flush_batch_delivers_all(self):
        """Flushing delivers all buffered events to batched subscribers."""
        obs = WebObserver()
        received = []
        obs.subscribe(lambda e: received.append(e))
        obs.enable_batching(500)

        e1 = _make_event(name="progress", etype=EventType.STEP)
        e2 = _make_event(name="progress", etype=EventType.STEP, entity_id="e2")
        obs.on_event(e1)
        obs.on_event(e2)
        obs._flush_batch()

        assert len(received) == 2
        assert received[0] is e1
        assert received[1] is e2

    def test_critical_events_bypass_batch(self):
        """CRITICAL events are delivered immediately even when batching is on."""
        obs = WebObserver()
        received = []
        obs.subscribe(lambda e: received.append(e))
        obs.enable_batching(500)

        # "experiment.failed" is CRITICAL in EventSummarizer
        critical = _make_event(name="failed", etype=EventType.EXPERIMENT)
        obs.on_event(critical)

        # Should be delivered immediately, not buffered
        assert len(received) == 1
        assert received[0] is critical

    def test_unbatched_subscriber_receives_immediately(self):
        """Subscriber with batched=False receives events immediately."""
        obs = WebObserver()
        immediate = []
        batched = []
        obs.subscribe(lambda e: immediate.append(e), batched=False)
        obs.subscribe(lambda e: batched.append(e), batched=True)
        obs.enable_batching(500)

        event = _make_event(name="progress", etype=EventType.STEP)
        obs.on_event(event)

        assert len(immediate) == 1
        assert len(batched) == 0  # still in buffer

        obs._flush_batch()
        assert len(batched) == 1

    def test_disable_batching_flushes_remaining(self):
        """disable_batching() flushes buffered events."""
        obs = WebObserver()
        received = []
        obs.subscribe(lambda e: received.append(e))
        obs.enable_batching(500)

        obs.on_event(_make_event(name="progress", etype=EventType.STEP))
        assert len(received) == 0

        obs.disable_batching()
        assert len(received) == 1

    def test_batch_thread_safety(self):
        """Concurrent on_event + flush should not crash or lose events."""
        obs = WebObserver()
        received = []
        obs.subscribe(lambda e: received.append(e))
        obs.enable_batching(100)
        barrier = threading.Barrier(5)

        def producer(eid):
            barrier.wait()
            obs.on_event(
                _make_event(name="progress", etype=EventType.STEP, entity_id=eid)
            )

        def flusher():
            barrier.wait()
            obs._flush_batch()

        threads = [threading.Thread(target=producer, args=(str(i),)) for i in range(4)]
        threads.append(threading.Thread(target=flusher))
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        # Flush remaining
        obs._flush_batch()
        # Every event reaches the subscriber exactly once, whether the
        # concurrent flusher or this final flush delivered it.  A producer
        # that crashed would drop its event and fail this check.
        assert len(received) == 4


# ── Phase 3: Persistence tests ────────────────────────────────────────


class TestWebObserverPersistence:
    def test_save_state_stores_gui_state(self):
        """save_state() returns a JSON-serializable dict of gui_state."""
        obs = WebObserver()
        obs.on_event(_make_event(name="started", etype=EventType.EXPERIMENT))
        state = obs.save_state()

        assert isinstance(state, dict)
        # Should contain counter keys
        assert "experiment.started_count" in state
        assert state["experiment.started_count"] == 1
        # Should be JSON-serializable
        json.dumps(state, default=str)

    def test_save_state_reads_the_locked_snapshot(self):
        """save_state() serialises get_gui_state()'s copy, not the live dict."""
        obs = WebObserver()
        obs.gui_state["live_only"] = 1
        snapshot = {"snapshot_only": 2}
        with patch.object(obs, "get_gui_state", return_value=snapshot) as reader:
            state = obs.save_state()
        reader.assert_called_once_with()
        assert state == snapshot

    def test_save_state_copies_while_holding_the_state_lock(self):
        """An event sent while save_state() copies the state waits for the copy.

        The copy waits until the sending thread runs (up to a few seconds),
        then gives it half a second to change the state.  Without the lock
        the thread changes it at once; with it, the thread cannot until the
        copy returns, so that half second is the whole wait.
        """
        obs = WebObserver()
        event = _make_event(name="started", etype=EventType.EXPERIMENT)
        started = threading.Event()
        changed = threading.Event()
        seen = {}

        def send():
            started.set()
            obs.on_event(event)

        class _State(dict):
            """A state dict whose first copy() sends an event from a thread."""

            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                changed.set()

            def copy(self):
                if "thread" not in seen:
                    thread = threading.Thread(target=send, daemon=True)
                    seen["thread"] = thread
                    thread.start()
                    seen["started"] = started.wait(timeout=5)
                    seen["changed"] = changed.wait(timeout=0.5)
                return dict(self)

        obs.gui_state = _State()
        state = obs.save_state()

        assert seen["started"] is True
        assert seen["changed"] is False
        assert state == {}
        seen["thread"].join(timeout=5)
        assert not seen["thread"].is_alive()
        assert obs.get_event_history() == [event]
        assert obs.gui_state["experiment.started_count"] == 1

    def test_restore_state_recovers_counters(self):
        """restore_state() populates gui_state from saved dict."""
        obs = WebObserver()
        saved = {
            "experiment.started_count": 5,
            "test.completed_count": 3,
            "custom_key": "value",
        }
        obs.restore_state(saved)

        assert obs.gui_state["experiment.started_count"] == 5
        assert obs.gui_state["test.completed_count"] == 3
        assert obs.gui_state["custom_key"] == "value"

    def test_restore_with_no_saved_state_noop(self):
        """restore_state({}) and restore_state(None-ish) are no-ops."""
        obs = WebObserver()
        obs.gui_state["existing"] = 42

        obs.restore_state({})
        assert obs.gui_state["existing"] == 42

        obs.restore_state(None)
        assert obs.gui_state["existing"] == 42
