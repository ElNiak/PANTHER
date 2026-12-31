"""A storage observer that is released leaves nothing behind and takes nothing else.

Releasing the experiment's storage observer unsubscribes it too, also when it
subscribed itself (``observers.storage.auto_register: true``): an observer
built while another one holds the id does not go on to write a later
experiment's events into its own folder. A registration that fails, or
that Ctrl-C interrupts, releases the observer built for it, and its caller gets
the original error. An observer that was in use before is not released then,
nor one that the id already points at.

A release forgets the registry entry and detaches the log handler before it
waits for an event being handled, so an interrupt that ends the wait, or an
error after it, leaves neither behind. It finds its handler by identity: another
observer that writes the same storage_observer.log keeps its own.
"""

import json
import logging
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.experiment.events import ExperimentCompletedEvent
from panther.core.events.test.events import TestCompletedEvent
from panther.core.experiment_observer import ExperimentObserverMixin
from panther.core.observer.factory import create_storage, get_observer_factory
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.observer.management.event_manager import EventManager

STORAGE_ID = "experiment_storage"
ERRORS = [RuntimeError, KeyboardInterrupt]
BOTH_THREADS_END = 5  # seconds

pytestmark = pytest.mark.usefixtures("no_handler_left")


class _Setup(ExperimentObserverMixin):
    """The experiment's storage observer setup, on the real event manager."""

    def __init__(self, folder: Path, auto_register: bool):
        self.global_config = GlobalConfig()
        self.global_config.observers.storage.auto_register = auto_register
        self.logs_dir = folder
        self.logger = MagicMock()
        self.event_manager = EventManager.get_instance()
        get_observer_factory(self.global_config).set_event_manager(self.event_manager)

    def registered(self) -> StorageObserver:
        """Return the observer that holds the experiment's storage id."""
        return self.event_manager.get_registered_observer(STORAGE_ID)[0]

    def end(self):
        """Release the storage observer as the experiment's cleanup does."""
        self._release_storage_observer(self.registered())
        self.event_manager.cleanup_scoped_observers("experiment")


@pytest.fixture(autouse=True)
def no_observer_registered():
    """Start with no storage observer and with a new event manager."""
    EventManager.reset_instance()
    StorageObserver.clear_instances()


def _subscribed() -> list:
    """Return each storage observer subscribed to every event."""
    return [
        observer
        for _, observer in EventManager.get_instance().global_observers
        if isinstance(observer, StorageObserver)
    ]


def _handlers_writing(folder: Path) -> list:
    """Return each logger's handlers that write the folder's storage log."""
    return [
        handler
        for logger in list(logging.root.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
        for handler in logger.handlers
        if getattr(handler, "filepath", None) == folder / "storage_observer.log"
    ]


def _left_behind(folder: Path) -> dict:
    """Return what an observer built at the folder still holds in the process."""
    return {
        "subscribed": len(_subscribed()),
        "handlers": len(_handlers_writing(folder)),
        "registry entries": StorageObserver.get_instance_count(),
    }


def _lines(log_method: MagicMock) -> list:
    """Return the lines a mocked logger method was given, built as logging does."""
    return [
        str(call.args[0]) % call.args[1:] if call.args[1:] else str(call.args[0])
        for call in log_method.call_args_list
    ]


NOTHING = {"subscribed": 0, "handlers": 0, "registry entries": 0}


def _passed(name: str) -> TestCompletedEvent:
    return TestCompletedEvent(test_id=name, total_duration_seconds=1.0)


def _held(observer: StorageObserver) -> int:
    """Return how many events the observer holds for their category files."""
    return sum(len(events) for events in observer.event_categories.values())


# What stays subscribed


def test_an_observer_that_subscribed_itself_beside_a_leftover_one_is_unsubscribed(
    tmp_path,
):
    # Only the storage step of the setup runs here, without the step before it
    # that closes a leftover observer. So the first one keeps the id, the second
    # one's own is released, and the third experiment's results do not reach the
    # second one's folder
    _Setup(tmp_path / "one", True).register_storage_observer()
    second = _Setup(tmp_path / "two", True)
    second.register_storage_observer()

    assert [o.storage_path for o in _subscribed()] == [tmp_path / "one"]

    second.end()
    third = _Setup(tmp_path / "three", True)
    third.register_storage_observer()
    third.event_manager.notify(_passed("third"))
    third.event_manager.notify(ExperimentCompletedEvent(experiment_id="third"))

    exports = sorted(tmp_path.glob("*/test_results_*.json"))
    assert [path.parent.name for path in exports] == ["three"]
    results = json.loads(exports[0].read_text())["results"]
    assert [result["test_name"] for result in results] == ["third"]


@pytest.mark.parametrize("auto_register", [False, True])
def test_a_release_unsubscribes_before_the_scope_is_cleaned_up(tmp_path, auto_register):
    setup = _Setup(tmp_path / "one", auto_register)
    setup.register_storage_observer()

    setup._release_storage_observer(setup.registered())

    assert _left_behind(tmp_path / "one") == NOTHING


def test_a_release_unsubscribes_an_observer_that_another_scopes_id_names_too(tmp_path):
    setup = _Setup(tmp_path / "one", False)
    setup.register_storage_observer()
    observer = setup.registered()
    setup.event_manager.register_observer_once(observer, "mine", scope="mine")
    observer.on_event(_passed("held"))

    setup.end()

    assert _held(observer) == 0
    assert _left_behind(tmp_path / "one") == NOTHING


def test_an_observer_that_cannot_be_unsubscribed_is_released_all_the_same(
    tmp_path, monkeypatch
):
    setup = _Setup(tmp_path / "one", False)
    setup.register_storage_observer()
    observer = setup.registered()
    raised = RuntimeError("unsubscribing")
    monkeypatch.setattr(
        setup.event_manager, "unregister_observer", MagicMock(side_effect=raised)
    )

    with pytest.raises(RuntimeError) as caught:
        setup._release_storage_observer(observer)

    assert caught.value is raised
    assert _handlers_writing(tmp_path / "one") == []
    assert StorageObserver.get_instance_count() == 0


# A registration that fails


@pytest.mark.parametrize("auto_register", [False, True])
@pytest.mark.parametrize("error", ERRORS)
def test_a_failed_registration_under_the_id_releases_the_observer_built(
    tmp_path, monkeypatch, auto_register, error
):
    setup = _Setup(tmp_path / "one", auto_register)
    raised = error("the id")
    monkeypatch.setattr(
        setup.event_manager, "register_observer_once", MagicMock(side_effect=raised)
    )

    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt) as caught:
            setup.register_storage_observer()
        assert caught.value is raised
    else:
        setup.register_storage_observer()
        assert raised in setup.logger.warning.call_args.args

    assert _left_behind(tmp_path / "one") == NOTHING


def _subscribe_then_raise(monkeypatch, event_manager, error):
    """Have the event manager raise once it has subscribed an observer."""
    subscribe = event_manager.register_observer

    def interrupted(*args, **kwargs):
        subscribe(*args, **kwargs)
        raise error

    monkeypatch.setattr(event_manager, "register_observer", interrupted)


@pytest.mark.parametrize("error", ERRORS)
def test_a_failed_self_registration_releases_the_observer_built(
    tmp_path, monkeypatch, error
):
    setup = _Setup(tmp_path / "one", True)
    raised = error("subscribing")
    _subscribe_then_raise(monkeypatch, setup.event_manager, raised)

    with pytest.raises(error) as caught:
        create_storage(
            name="named",
            global_config=setup.global_config,
            storage_path=str(tmp_path / "one"),
        )

    assert caught.value is raised
    assert _left_behind(tmp_path / "one") == NOTHING
    assert get_observer_factory().get_observer("named") is None


def test_a_second_interrupt_while_a_registration_is_undone_leaves_nothing(
    tmp_path, monkeypatch
):
    setup = _Setup(tmp_path / "one", True)
    refuse = MagicMock(side_effect=KeyboardInterrupt("first"))
    monkeypatch.setattr(setup.event_manager, "register_observer", refuse)
    again = MagicMock(side_effect=KeyboardInterrupt("second"))
    monkeypatch.setattr(setup.event_manager, "unregister_observer", again)

    with pytest.raises(KeyboardInterrupt):
        create_storage(
            name="named",
            global_config=setup.global_config,
            storage_path=str(tmp_path / "one"),
        )

    again.assert_called_once()
    assert get_observer_factory().get_observer("named") is None
    assert _left_behind(tmp_path / "one") == NOTHING


def test_a_release_that_fails_too_leaves_the_registrations_error_to_the_caller(
    tmp_path, monkeypatch
):
    setup = _Setup(tmp_path / "one", True)
    logger = MagicMock()
    monkeypatch.setattr(get_observer_factory(), "logger", logger)
    raised = RuntimeError("subscribing")
    _subscribe_then_raise(monkeypatch, setup.event_manager, raised)
    monkeypatch.setattr(
        StorageObserver, "release", MagicMock(side_effect=OSError("closing"))
    )

    with pytest.raises(RuntimeError) as caught:
        create_storage(
            global_config=setup.global_config, storage_path=str(tmp_path / "one")
        )

    assert caught.value is raised
    assert _lines(logger.warning) == [
        "Undoing a storage observer's failed registration raised: closing"
    ]
    assert _subscribed() == []


def test_a_failed_self_registration_gives_back_the_name_but_not_the_subscription(
    tmp_path, monkeypatch
):
    setup = _Setup(tmp_path / "one", True)
    before = create_storage(
        name="named",
        global_config=setup.global_config,
        storage_path=str(tmp_path / "before"),
    )
    _subscribe_then_raise(monkeypatch, setup.event_manager, RuntimeError("no"))

    with pytest.raises(RuntimeError):
        create_storage(
            name="named",
            global_config=setup.global_config,
            storage_path=str(tmp_path / "one"),
        )

    assert get_observer_factory().get_observer("named") is before
    assert _subscribed() == []
    assert _handlers_writing(tmp_path / "one") == []
    assert len(_handlers_writing(tmp_path / "before")) == 1


@pytest.mark.parametrize("auto_register", [False, True])
def test_a_failed_registration_leaves_an_observer_that_was_in_use_before(
    tmp_path, monkeypatch, auto_register
):
    setup = _Setup(tmp_path / "one", auto_register)
    owned = StorageObserver(str(tmp_path / "one"))
    setup.event_manager.register_observer(owned)
    owned.on_event(_passed("held"))
    refuse = MagicMock(side_effect=RuntimeError("refused"))
    monkeypatch.setattr(setup.event_manager, "register_observer", refuse)
    monkeypatch.setattr(setup.event_manager, "register_observer_once", refuse)

    setup.register_storage_observer()

    setup.logger.warning.assert_called_once()
    assert _subscribed() == [owned]
    assert _held(owned) == 1
    assert len(_handlers_writing(tmp_path / "one")) == 1
    assert StorageObserver(str(tmp_path / "one")) is owned


def test_an_observer_in_use_before_is_kept_when_another_one_holds_the_id(tmp_path):
    _Setup(tmp_path / "one", False).register_storage_observer()
    owned = StorageObserver(str(tmp_path / "two"))
    owned.on_event(_passed("held"))
    second = _Setup(tmp_path / "two", False)

    second.register_storage_observer()

    line = _lines(second.logger.debug)[-1]
    assert line.endswith(
        f"the one built for {tmp_path / 'two'} is in use elsewhere and is not released"
    )
    assert _held(owned) == 1
    assert len(_handlers_writing(tmp_path / "two")) == 1
    assert StorageObserver(str(tmp_path / "two")) is owned


@pytest.mark.parametrize("error", ERRORS)
def test_an_error_once_the_id_is_taken_leaves_the_registered_observer(
    tmp_path, monkeypatch, error
):
    # The id keeps pointing at the observer, so a released one would leave every
    # later experiment in the process without an export
    setup = _Setup(tmp_path / "one", False)
    register = setup.event_manager.register_observer_once

    def registers_then_raises(*args, **kwargs):
        register(*args, **kwargs)
        raise error("late")

    monkeypatch.setattr(
        setup.event_manager, "register_observer_once", registers_then_raises
    )

    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt, match="late"):
            setup.register_storage_observer()
    else:
        setup.register_storage_observer()
        # The export is written, so the warning does not say that it will not be
        assert _lines(setup.logger.warning) == [
            "Failed to create the experiment's storage observer: late."
        ]

    assert _lines(setup.logger.debug)[-1] == (
        "Registering the experiment's StorageObserver failed; the one built for "
        f"{tmp_path / 'one'} is registered all the same and is not released"
    )
    assert _subscribed() == [setup.registered()]
    setup.event_manager.notify(_passed("later"))
    setup.event_manager.notify(ExperimentCompletedEvent(experiment_id="later"))
    assert len(list((tmp_path / "one").glob("test_results_*.json"))) == 1


@pytest.mark.parametrize("error", ERRORS)
def test_a_failed_question_about_the_id_does_not_keep_the_observer(
    tmp_path, monkeypatch, error
):
    setup = _Setup(tmp_path / "one", True)
    monkeypatch.setattr(
        setup.event_manager,
        "register_observer_once",
        MagicMock(side_effect=error("original")),
    )
    monkeypatch.setattr(
        setup.event_manager,
        "get_registered_observer",
        MagicMock(side_effect=error("asking")),
    )

    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            setup.register_storage_observer()
    else:
        setup.register_storage_observer()
        assert _lines(setup.logger.warning) == [
            "Asking which observer holds 'experiment_storage' failed: asking",
            "Failed to create the experiment's storage observer: original. "
            "No experiment-level storage export will be written.",
        ]

    assert _left_behind(tmp_path / "one") == NOTHING


@pytest.mark.parametrize("error", ERRORS)
def test_a_release_that_fails_does_not_hide_why_the_registration_failed(
    tmp_path, monkeypatch, error
):
    setup = _Setup(tmp_path / "one", False)
    raised = error("the id")
    monkeypatch.setattr(
        setup.event_manager, "register_observer_once", MagicMock(side_effect=raised)
    )
    monkeypatch.setattr(
        StorageObserver, "release", MagicMock(side_effect=OSError("closing"))
    )

    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt) as caught:
            setup.register_storage_observer()
        assert caught.value is raised
    else:
        setup.register_storage_observer()
        assert raised in setup.logger.warning.call_args.args

    assert _lines(setup.logger.warning)[0] == (
        "Registering the experiment's StorageObserver failed; releasing the one "
        f"built for {tmp_path / 'one'} failed: closing"
    )


def test_a_failed_release_beside_a_leftover_observer_is_not_called_released(
    tmp_path, monkeypatch
):
    _Setup(tmp_path / "one", False).register_storage_observer()
    second = _Setup(tmp_path / "two", False)
    monkeypatch.setattr(
        StorageObserver, "release", MagicMock(side_effect=OSError("closing"))
    )

    second.register_storage_observer()

    (line,) = _lines(second.logger.warning)
    assert line.endswith(
        f"releasing the one built for {tmp_path / 'two'} failed: closing"
    )
    assert not [x for x in _lines(second.logger.debug) if "StorageObserver" in x]


@pytest.mark.parametrize("auto_register", [False, True])
def test_a_failed_registration_releases_an_observer_that_was_closed_before(
    tmp_path, monkeypatch, auto_register
):
    setup = _Setup(tmp_path / "one", auto_register)
    closed = StorageObserver(str(tmp_path / "one"))
    closed.close()
    refuse = MagicMock(side_effect=RuntimeError("refused"))
    monkeypatch.setattr(setup.event_manager, "register_observer", refuse)
    monkeypatch.setattr(setup.event_manager, "register_observer_once", refuse)

    setup.register_storage_observer()

    assert _left_behind(tmp_path / "one") == NOTHING


def test_a_closed_observer_handed_back_under_its_own_name_loses_the_name(
    tmp_path, monkeypatch
):
    setup = _Setup(tmp_path / "one", True)
    asked = {
        "name": "named",
        "global_config": setup.global_config,
        "storage_path": str(tmp_path / "one"),
    }
    create_storage(**asked).close()
    _subscribe_then_raise(monkeypatch, setup.event_manager, RuntimeError("no"))

    with pytest.raises(RuntimeError):
        create_storage(**asked)

    assert get_observer_factory().get_observer("named") is None
    assert _left_behind(tmp_path / "one") == NOTHING


# Two observers on one storage_observer.log


def test_a_second_release_leaves_the_handler_of_a_later_observer(tmp_path):
    first = StorageObserver(str(tmp_path / "one"))
    first.release()
    later = StorageObserver(str(tmp_path / "one"))

    first.release()

    assert later is not first
    assert StorageObserver(str(tmp_path / "one")) is later
    later.logger.warning("from the later one")
    log = (tmp_path / "one" / "storage_observer.log").read_text()
    assert log.count("from the later one") == 1


def test_a_release_leaves_the_handler_of_another_observer_on_the_file(tmp_path):
    # clear_instances forgets the first observer without releasing it, so the
    # second one writes the same file through a handler of its own
    first = StorageObserver(str(tmp_path / "one"))
    StorageObserver.clear_instances()
    second = StorageObserver(str(tmp_path / "one"))
    assert len(_handlers_writing(tmp_path / "one")) == 2

    first.release()

    assert len(_handlers_writing(tmp_path / "one")) == 1
    second.logger.warning("from the second one")
    log = (tmp_path / "one" / "storage_observer.log").read_text()
    assert log.count("from the second one") == 1


# A release while an event is being handled


class _InterruptedLock:
    """A lock whose wait is ended by an interrupt."""

    def __init__(self, interrupt):
        self.interrupt = interrupt

    def __enter__(self):
        raise self.interrupt

    def __exit__(self, *exc_info):
        return False


def test_an_interrupt_that_ends_the_wait_leaves_no_handler_and_no_entry(
    tmp_path, monkeypatch
):
    setup = _Setup(tmp_path / "one", True)
    setup.register_storage_observer()
    observer = setup.registered()
    interrupt = KeyboardInterrupt("waiting")
    monkeypatch.setattr(observer, "_handling_lock", _InterruptedLock(interrupt))

    with pytest.raises(KeyboardInterrupt) as caught:
        setup._release_storage_observer(observer)

    assert caught.value is interrupt
    assert _left_behind(tmp_path / "one") == NOTHING


def test_an_error_while_the_results_are_dropped_leaves_no_handler_and_no_entry(
    tmp_path, monkeypatch
):
    observer = StorageObserver(str(tmp_path / "one"))
    raised = RuntimeError("clearing")
    monkeypatch.setattr(
        observer.results_manager, "clear_results", MagicMock(side_effect=raised)
    )

    with pytest.raises(RuntimeError) as caught:
        observer.release()

    assert caught.value is raised
    assert _left_behind(tmp_path / "one") == NOTHING


def test_a_log_that_cannot_be_closed_does_not_keep_the_held_events(
    tmp_path, monkeypatch
):
    observer = StorageObserver(str(tmp_path / "one"))
    observer.on_event(_passed("held"))
    (handler,) = _handlers_writing(tmp_path / "one")
    monkeypatch.setattr(handler, "close", MagicMock(side_effect=OSError("full")))

    with pytest.raises(OSError, match="full"):
        observer.release()

    assert _held(observer) == 0
    assert _left_behind(tmp_path / "one") == NOTHING


class _AnnouncingLock:
    """A lock that calls back before a given thread waits to take it."""

    def __init__(self, lock, thread, announce):
        self.lock = lock
        self.thread = thread
        self.announce = announce

    def __enter__(self):
        if threading.current_thread() is self.thread:
            self.announce()
        return self.lock.__enter__()

    def __exit__(self, *exc_info):
        return self.lock.__exit__(*exc_info)


def test_a_construction_while_a_release_waits_gets_an_observer_of_its_own(
    tmp_path, monkeypatch
):
    observer = StorageObserver(str(tmp_path / "one"))
    built = []

    def build_another():
        built.append(StorageObserver(str(tmp_path / "one")))
        built[0].logger.warning("while the release waits")

    monkeypatch.setattr(
        observer,
        "_handling_lock",
        _AnnouncingLock(
            observer._handling_lock, threading.current_thread(), build_another
        ),
    )

    observer.release()

    (later,) = built
    assert later is not observer
    assert StorageObserver(str(tmp_path / "one")) is later
    later.logger.warning("after the release")
    log = (tmp_path / "one" / "storage_observer.log").read_text()
    assert log.count("while the release waits") == 1
    assert log.count("after the release") == 1


def test_a_release_waits_for_the_event_being_handled_and_drops_all_of_it(
    tmp_path, monkeypatch
):
    # The event's handling pauses before it records the test's result. It goes
    # on once the release is about to wait for it, and then takes the event
    # manager's lock: a release that held that lock while it waits would stop
    # both threads. A release that did not wait would clear the lists first,
    # and the event and its result would stay
    setup = _Setup(tmp_path / "one", True)
    setup.register_storage_observer()
    observer = setup.registered()
    handling, release_waits = threading.Event(), threading.Event()
    subscribed_at_the_wait = []
    record = observer.results_manager.on_event

    def record_once_the_release_waits(event):
        handling.set()
        assert release_waits.wait(timeout=30)
        setup.event_manager.has_observer(STORAGE_ID)
        return record(event)

    monkeypatch.setattr(
        observer.results_manager, "on_event", record_once_the_release_waits
    )

    def release():
        try:
            setup._release_storage_observer(observer)
        finally:
            # A release that takes no lock lets the handling go on at its end
            release_waits.set()

    def announce():
        subscribed_at_the_wait.append(len(_subscribed()))
        release_waits.set()

    releaser = threading.Thread(target=release, daemon=True)
    monkeypatch.setattr(
        observer,
        "_handling_lock",
        _AnnouncingLock(observer._handling_lock, releaser, announce),
    )
    sender = threading.Thread(
        target=setup.event_manager.notify, args=(_passed("overlapping"),), daemon=True
    )

    sender.start()
    assert handling.wait(timeout=30)
    releaser.start()
    # Both end within milliseconds, unless each holds the lock that the other
    # one waits for
    deadline = time.monotonic() + BOTH_THREADS_END
    for thread in (sender, releaser):
        thread.join(timeout=max(0.0, deadline - time.monotonic()))

    assert not sender.is_alive()
    assert not releaser.is_alive()
    assert _held(observer) == 0
    assert observer.pending_events == []
    assert observer.results_manager.get_summary()["total_tests"] == 0
    # Unsubscribed first, so no later event is on its way to the observer
    assert subscribed_at_the_wait == [0]
    assert _left_behind(tmp_path / "one") == NOTHING
    # The event itself was handled whole: it is in the observer's own file
    events = (tmp_path / "one" / "events.jsonl").read_text().splitlines()
    assert len(events) == 1
