"""After each test, run_tests clears the duplicate cache, even when cleanup fails.

``run_tests`` cleans up a test's test-scoped observers once the test ends, and
then clears the event manager's duplicate cache, so that the next test's
events are not dropped as repeats of this test's.  A failed observer cleanup is
warned about and does not skip the clear, and a failed clear is warned about and
does not stop the run.  The clear logs at DEBUG, so a console that shows INFO
lines does not show one after every test.

The cleanup itself finishes when unregistering an observer raises: every observer
of the scope is dropped, and one warning names each one whose unregistering raised,
with its error's type.  An interrupt during the removal leaves the scope empty too,
and goes on to the caller.  One that falls before the removal or in its last step can
leave part of the scope, which the next cleanup of that scope removes.
"""

import gc
import logging
import weakref
from contextlib import nullcontext
from unittest.mock import patch

import pytest

from panther.core.events.service.events import ServiceStoppedEvent

CLEARED = "Cleared the event duplicate cache"


def _stopped_event():
    """Return a new event that repeats every other one's id and data."""
    return ServiceStoppedEvent(
        service_id="server", service_name="server", reason="teardown"
    )


class _StoppedEvents:
    """Record every ServiceStoppedEvent the event manager delivers."""

    def __init__(self):
        self.seen = []

    def on_event(self, event):
        if isinstance(event, ServiceStoppedEvent):
            self.seen.append(event)


class _Incomparable(_StoppedEvents):
    """A recorder whose ``!=`` raises.

    Its ``==`` works, so observers can still be registered after it:
    registration compares with ``==``.  Unregistering compares by identity, so
    it never calls this ``!=``.
    """

    def __ne__(self, other):
        raise RuntimeError("comparison broke")


class _Unprintable(Exception):
    """An error whose text cannot be built."""

    def __str__(self):
        raise ValueError("str broke")


class _Case:
    """A test case with a real config and directory whose run sends one event."""

    def __init__(self, config, test_dir, event_manager):
        self.test_config = config
        self.test_experiment_dir = test_dir
        self.event_manager = event_manager
        self.runs = 0

    def run(self):
        self.runs += 1
        self.event_manager.notify(_stopped_event())
        return True


@pytest.fixture
def manager(real_experiment_manager):
    """Return a real manager that runs its tests, cleaned up after the test."""
    real_experiment_manager.dry_run = False
    # Under the progress bar run_tests raises every console handler to WARNING,
    # and records_of's handler counts as one
    real_experiment_manager.global_config.progress.redirect_logging = False
    real_experiment_manager.metrics_collector = None
    emitter = real_experiment_manager.experiment_emitter
    emitter.emit_initialized(config={"experiment_name": "cache-clear"})
    emitter.emit_plugin_loading_started()
    yield real_experiment_manager
    real_experiment_manager.cleanup()


@pytest.fixture
def case(manager, minimal_test_config, tmp_path):
    """Build a named test case that sends its event through ``manager``."""

    def build(name):
        config = minimal_test_config.model_copy(update={"name": name})
        test_dir = tmp_path / name
        test_dir.mkdir()
        return _Case(config, test_dir, manager.event_manager)

    return build


@pytest.fixture
def records_of(caplog):
    """Capture a logger's records at DEBUG and above, whatever its propagation."""
    attached = []

    def capture(logger):
        # A propagating logger already reaches caplog's handler through the root
        if not logger.propagate:
            logger.addHandler(caplog.handler)
            attached.append(logger)
        caplog.set_level(logging.DEBUG, logger=logger.name)
        return caplog

    yield capture
    for logger in attached:
        logger.removeHandler(caplog.handler)


def _messages(log, level, start):
    """Return the captured messages of ``level`` that begin with ``start``."""
    return [
        record.getMessage()
        for record in log.records
        if record.levelno == level and record.getMessage().startswith(start)
    ]


def test_a_failed_observer_cleanup_still_clears_the_caches_after_each_test(
    manager, case, records_of
):
    """The next test's repeated event is delivered, and the error is warned about."""
    event_manager = manager.event_manager
    stopped = _StoppedEvents()
    event_manager.register_observer(stopped)
    manager.test_cases = [case("first"), case("second")]
    log = records_of(manager.logger)
    failing_cleanup = patch.object(
        event_manager,
        "cleanup_scoped_observers",
        side_effect=RuntimeError("cleanup broke"),
    )
    counted_clear = patch.object(
        event_manager,
        "clear_signature_cache",
        wraps=event_manager.clear_signature_cache,
    )

    with failing_cleanup, counted_clear as clear:
        manager.run_tests()

    assert clear.call_count == 2
    # The cache, had it kept the first test's event, would drop the second's
    assert len(stopped.seen) == 2
    assert stopped.seen[0].content_signature == stopped.seen[1].content_signature
    assert _messages(log, logging.WARNING, "Failed to c") == [
        "Failed to cleanup test observers for first: cleanup broke",
        "Failed to cleanup test observers for second: cleanup broke",
    ]


def test_a_failed_clear_is_warned_about_after_each_test_and_stops_no_test(
    manager, case, records_of
):
    """Both tests run, and each failed clear is a warning that names its test."""
    first, second = manager.test_cases = [case("first"), case("second")]
    log = records_of(manager.logger)

    with patch.object(
        manager.event_manager,
        "clear_signature_cache",
        side_effect=RuntimeError("clear broke"),
    ):
        assert manager.run_tests() is True

    assert (first.runs, second.runs) == (1, 1)
    assert _messages(log, logging.WARNING, "Failed to c") == [
        "Failed to clear the event duplicate cache after test first: clear broke",
        "Failed to clear the event duplicate cache after test second: clear broke",
    ]
    assert _messages(log, logging.DEBUG, "Cleaned up test-scoped observers") == [
        "Cleaned up test-scoped observers for test: first",
        "Cleaned up test-scoped observers for test: second",
    ]


def _register(event_manager, observers, outside=None):
    """Register each observer under its name in the test scope, and one outside.

    "storage" subscribes to one event type, the others to every event.
    """
    outside = outside or _StoppedEvents()
    event_manager.register_observer(outside)
    for name, observer in observers.items():
        event_types = ["service.stopped"] if name == "storage" else None
        event_manager.register_observer_once(
            observer, name, scope="test", event_types=event_types
        )
    return outside


def _assert_only_the_outside_observer_is_left(event_manager, observers, outside):
    """The scope and its ids are gone, and an event reaches ``outside`` only."""
    assert "test" not in event_manager.get_scoped_observer_count()
    assert [name for name in observers if event_manager.has_observer(name)] == []
    event_manager.notify(_stopped_event())
    assert len(outside.seen) == 1
    assert {name: len(observer.seen) for name, observer in observers.items()} == {
        name: 0 for name in observers
    }


def _failing_unregister(event_manager, observers, errors):
    """Return a patch under which unregistering some of the observers raises.

    ``errors`` maps the name of such an observer to its error.
    """
    unregister = event_manager.unregister_observer

    def unregister_or_raise(observer):
        for name, error in errors.items():
            if observer is observers[name]:
                raise error
        unregister(observer)

    return patch.object(event_manager, "unregister_observer", unregister_or_raise)


def test_a_scope_cleanup_drops_every_observer_and_names_each_that_raised(
    manager, records_of
):
    """Six of eight observers raise when unregistered; one warning names the six.

    With six names, an order that comes from a set is the sorted one by chance
    for about one hash seed in 720.
    """
    event_manager = manager.event_manager
    stuck = ["audit", "console", "metrics", "report", "state", "storage"]
    observers = {name: _StoppedEvents() for name in ["logger", *stuck, "trace"]}
    outside = _register(event_manager, observers)
    log = records_of(event_manager.logger)
    errors = {name: RuntimeError(f"{name} is stuck") for name in stuck}

    with _failing_unregister(event_manager, observers, errors):
        event_manager.cleanup_scoped_observers("test")

    named = ", ".join(f"{name} (RuntimeError: {name} is stuck)" for name in stuck)
    assert _messages(log, logging.WARNING, "Unregistering") == [
        "Unregistering 6 observers from scope 'test' raised; their ids were removed "
        f"all the same: {named}"
    ]
    assert _messages(log, logging.INFO, "Cleaned up") == [
        "Cleaned up 8 observers from scope 'test'"
    ]
    # Each error's stack is in the log too, at DEBUG
    tracebacks = {
        record.getMessage(): record.exc_info[1]
        for record in log.records
        if record.levelno == logging.DEBUG and record.exc_info
    }
    assert tracebacks == {
        f"Unregistering observer '_StoppedEvents' with ID '{name}' raised": error
        for name, error in errors.items()
    }
    _assert_only_the_outside_observer_is_left(event_manager, observers, outside)


def test_an_error_without_a_text_is_named_by_its_type(manager, records_of):
    """No empty brackets, and a text that cannot be built loses no warning."""
    event_manager = manager.event_manager
    observers = {"bare": _StoppedEvents(), "unprintable": _StoppedEvents()}
    outside = _register(event_manager, observers)
    log = records_of(event_manager.logger)
    errors = {"bare": AssertionError(), "unprintable": _Unprintable()}

    with _failing_unregister(event_manager, observers, errors):
        event_manager.cleanup_scoped_observers("test")

    assert _messages(log, logging.WARNING, "Unregistering") == [
        "Unregistering 2 observers from scope 'test' raised; their ids were removed "
        "all the same: bare (AssertionError), unprintable (_Unprintable)"
    ]
    assert _messages(log, logging.DEBUG, "The text of") == [
        "The text of a _Unprintable cannot be built; naming it by its type"
    ]
    _assert_only_the_outside_observer_is_left(event_manager, observers, outside)


def test_an_observer_that_fails_under_several_ids_is_named_under_each(
    manager, records_of
):
    """The scope's other ids for the same observer do not hide a failed one."""
    event_manager = manager.event_manager
    observer = _StoppedEvents()
    for name in ("first", "second", "third"):
        event_manager.register_observer_once(observer, name, scope="test")
    log = records_of(event_manager.logger)

    with patch.object(
        event_manager, "unregister_observer", side_effect=RuntimeError("stuck")
    ):
        event_manager.cleanup_scoped_observers("test")

    assert _messages(log, logging.WARNING, "Unregistering") == [
        "Unregistering 3 observers from scope 'test' raised; their ids were removed "
        "all the same: first (RuntimeError: stuck), second (RuntimeError: stuck), "
        "third (RuntimeError: stuck)"
    ]
    event_manager.notify(_stopped_event())
    assert observer.seen == []


def test_a_failed_observer_that_another_scope_came_to_hold_keeps_its_events(
    manager, records_of
):
    """An unregister that registers it elsewhere and then raises drops only the id."""
    event_manager = manager.event_manager
    observer = _StoppedEvents()
    event_manager.register_observer_once(observer, "moving", scope="test")
    log = records_of(event_manager.logger)

    def move_and_raise(observer):
        event_manager.register_observer_once(observer, "moved", scope="experiment")
        raise RuntimeError("moved, then stuck")

    with patch.object(event_manager, "unregister_observer", move_and_raise):
        event_manager.cleanup_scoped_observers("test")

    assert _messages(log, logging.WARNING, "Unregistering") == [
        "Unregistering 1 observers from scope 'test' raised; their ids were removed "
        "all the same: moving (RuntimeError: moved, then stuck)"
    ]
    assert event_manager.has_observer("moving") is False
    assert event_manager.has_observer("moved") is True
    event_manager.notify(_stopped_event())
    assert len(observer.seen) == 1


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_a_new_id_in_the_cleaned_scope_does_not_keep_its_observer(manager, error):
    """Only an id in another scope keeps an observer whose unregistering stopped."""
    event_manager = manager.event_manager
    observer = _StoppedEvents()
    event_manager.register_observer_once(observer, "old", scope="test")

    def rename_and_raise(observer):
        event_manager.register_observer_once(observer, "new", scope="test")
        raise error

    interrupted = error is KeyboardInterrupt
    expected = pytest.raises(KeyboardInterrupt) if interrupted else nullcontext()
    with patch.object(event_manager, "unregister_observer", rename_and_raise):
        with expected:
            event_manager.cleanup_scoped_observers("test")

    event_manager.notify(_stopped_event())
    assert observer.seen == []


@pytest.mark.parametrize("error", [None, RuntimeError, KeyboardInterrupt])
def test_an_id_that_moved_to_another_scope_during_the_cleanup_stays_there(
    manager, error
):
    """The first unregister empties the scope and registers every id elsewhere."""
    event_manager = manager.event_manager
    observers = {name: _StoppedEvents() for name in ("logger", "metrics", "storage")}
    _register(event_manager, observers)
    unregister = event_manager.unregister_observer
    asked = []

    def move_all(observer):
        asked.append(observer)
        if len(asked) > 1:
            return unregister(observer)
        event_manager.cleanup_scoped_observers("test")
        for name, moved in observers.items():
            event_manager.register_observer_once(moved, name, scope="experiment")
        if error:
            raise error

    interrupted = error is KeyboardInterrupt
    expected = pytest.raises(KeyboardInterrupt) if interrupted else nullcontext()
    with patch.object(event_manager, "unregister_observer", move_all):
        with expected:
            event_manager.cleanup_scoped_observers("test")

    assert "test" not in event_manager.get_scoped_observer_count()
    assert all(event_manager.has_observer(name) for name in observers)
    event_manager.notify(_stopped_event())
    assert [len(observer.seen) for observer in observers.values()] == [1, 1, 1]


def test_an_observer_whose_comparison_raises_keeps_no_other_one_registered(
    manager, records_of
):
    """Unregistering compares by identity, so such an observer fails none."""
    event_manager = manager.event_manager
    observers = {
        "logger": _StoppedEvents(),
        "odd": _Incomparable(),
        "storage": _StoppedEvents(),
    }
    outside = _register(event_manager, observers)
    log = records_of(event_manager.logger)

    event_manager.cleanup_scoped_observers("test")

    assert _messages(log, logging.WARNING, "Unregistering") == []
    _assert_only_the_outside_observer_is_left(event_manager, observers, outside)


def test_no_healthy_observer_is_named_for_one_outside_the_scope(manager, records_of):
    """An observer outside the scope that cannot be compared causes no warning."""
    event_manager = manager.event_manager
    observers = {name: _StoppedEvents() for name in ("logger", "metrics", "storage")}
    odd = _register(event_manager, observers, outside=_Incomparable())
    log = records_of(event_manager.logger)

    event_manager.cleanup_scoped_observers("test")

    assert _messages(log, logging.WARNING, "Unregistering") == []
    _assert_only_the_outside_observer_is_left(event_manager, observers, odd)


def test_an_interrupted_scope_cleanup_still_empties_the_scope(manager):
    """An interrupt at the second of three observers comes out, and none is left."""
    event_manager = manager.event_manager
    observers = {name: _StoppedEvents() for name in ("logger", "metrics", "storage")}
    outside = _register(event_manager, observers)
    unregister = event_manager.unregister_observer
    asked = []

    def interrupted_unregister(observer):
        asked.append(observer)
        if len(asked) == 2:
            raise KeyboardInterrupt
        unregister(observer)

    with patch.object(event_manager, "unregister_observer", interrupted_unregister):
        with pytest.raises(KeyboardInterrupt):
            event_manager.cleanup_scoped_observers("test")

    assert len(asked) == 2
    _assert_only_the_outside_observer_is_left(event_manager, observers, outside)


def test_a_failure_before_an_interrupt_is_named_too(manager, records_of):
    """An interrupted cleanup still logs the warning, but not the count."""
    event_manager = manager.event_manager
    observers = {name: _StoppedEvents() for name in ("logger", "metrics", "storage")}
    outside = _register(event_manager, observers)
    log = records_of(event_manager.logger)
    asked = []

    def fail_then_interrupt(observer):
        asked.extend(name for name in observers if observers[name] is observer)
        raise RuntimeError("stuck") if len(asked) == 1 else KeyboardInterrupt

    with patch.object(event_manager, "unregister_observer", fail_then_interrupt):
        with pytest.raises(KeyboardInterrupt):
            event_manager.cleanup_scoped_observers("test")

    assert len(asked) == 2
    assert _messages(log, logging.WARNING, "Unregistering") == [
        "Unregistering 1 observers from scope 'test' raised; their ids were removed "
        f"all the same: {asked[0]} (RuntimeError: stuck)"
    ]
    assert _messages(log, logging.INFO, "Cleaned up") == []
    _assert_only_the_outside_observer_is_left(event_manager, observers, outside)


@pytest.mark.parametrize("interrupted", [True, False])
def test_a_warning_that_cannot_be_logged_does_not_replace_an_interrupt(
    manager, interrupted
):
    """The scope is empty either way; with no interrupt the logging error comes out."""
    event_manager = manager.event_manager
    observers = {name: _StoppedEvents() for name in ("logger", "metrics", "storage")}
    outside = _register(event_manager, observers)
    asked = []

    def fail_then_interrupt(observer):
        asked.append(observer)
        if interrupted and len(asked) == 2:
            raise KeyboardInterrupt
        raise RuntimeError("stuck")

    with patch.object(event_manager, "unregister_observer", fail_then_interrupt):
        with patch.object(
            event_manager.logger, "warning", side_effect=OSError("disk full")
        ) as warning:
            with pytest.raises(KeyboardInterrupt if interrupted else OSError):
                event_manager.cleanup_scoped_observers("test")

    assert warning.call_count == 1
    _assert_only_the_outside_observer_is_left(event_manager, observers, outside)


@pytest.mark.parametrize("interrupted", [True, False])
def test_a_scope_cleaned_again_during_its_cleanup_raises_no_error_of_its_own(
    manager, records_of, interrupted
):
    """An interrupt after the inner cleanup reaches the caller as it is.

    Each id is counted once, by the cleanup that removed it.
    """
    event_manager = manager.event_manager
    observers = {name: _StoppedEvents() for name in ("logger", "metrics", "storage")}
    outside = _register(event_manager, observers)
    log = records_of(event_manager.logger)
    unregister = event_manager.unregister_observer
    asked = []

    def clean_again(observer):
        asked.append(observer)
        if len(asked) == 1:
            event_manager.cleanup_scoped_observers("test")
            if interrupted:
                raise KeyboardInterrupt
        unregister(observer)

    expected = pytest.raises(KeyboardInterrupt) if interrupted else nullcontext()
    with patch.object(event_manager, "unregister_observer", clean_again):
        with expected:
            event_manager.cleanup_scoped_observers("test")

    counts = ["Cleaned up 3 observers from scope 'test'"]
    if not interrupted:
        counts.append("Cleaned up 0 observers from scope 'test'")
    assert _messages(log, logging.INFO, "Cleaned up") == counts
    assert len(_messages(log, logging.DEBUG, "Removed observer")) == 3
    _assert_only_the_outside_observer_is_left(event_manager, observers, outside)


def test_an_interrupted_scope_cleanup_keeps_what_another_scope_holds(manager):
    """Only the observers that no other scope holds lose their subscription.

    The first of the scope's own observers to be unregistered interrupts.  The
    ids come from a set, so there are six of each kind: all six shared ones come
    before it for about one hash seed in 924.
    """
    event_manager = manager.event_manager
    own = {f"own-{number}": _StoppedEvents() for number in range(6)}
    shared = {f"shared-{number}": _StoppedEvents() for number in range(6)}
    _register(event_manager, {**own, **shared})
    for name, observer in shared.items():
        event_manager.register_observer_once(
            observer, f"kept-{name}", scope="experiment"
        )

    with patch.object(
        event_manager, "unregister_observer", side_effect=KeyboardInterrupt
    ):
        with pytest.raises(KeyboardInterrupt):
            event_manager.cleanup_scoped_observers("test")

    assert "test" not in event_manager.get_scoped_observer_count()
    event_manager.notify(_stopped_event())
    assert [len(observer.seen) for observer in own.values()] == [0] * 6
    assert [len(observer.seen) for observer in shared.values()] == [1] * 6


def test_a_failing_cleanup_keeps_no_dropped_observer_in_memory(manager, caplog):
    """The dropped observer is freed at once, not by a later garbage collection."""
    event_manager = manager.event_manager
    # A DEBUG record holds the error's stack, and with it the observer, for as
    # long as a capturing handler holds the record
    caplog.set_level(logging.INFO, logger=event_manager.logger.name)
    observer = _StoppedEvents()
    event_manager.register_observer_once(observer, "stuck", scope="test")
    dropped = weakref.ref(observer)
    del observer
    refusals = []

    def refuse(observer):
        refusals.append("refused")
        raise RuntimeError("stuck")

    collecting = gc.isenabled()
    gc.disable()
    try:
        with patch.object(event_manager, "unregister_observer", refuse):
            event_manager.cleanup_scoped_observers("test")
        still_alive = dropped() is not None
    finally:
        if collecting:
            gc.enable()

    assert refusals == ["refused"]
    assert not still_alive


def test_clearing_the_caches_logs_its_line_at_debug(manager, records_of):
    """The clear's one line is a DEBUG record, never INFO."""
    event_manager = manager.event_manager
    log = records_of(event_manager.logger)

    event_manager.clear_signature_cache()

    levels = [
        record.levelno
        for record in log.records
        if record.getMessage().startswith(CLEARED)
    ]
    assert levels == [logging.DEBUG]
