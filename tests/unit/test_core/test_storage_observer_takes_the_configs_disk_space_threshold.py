"""A test's storage observer takes fast_fail.disk_space_threshold_gb.

create_storage builds a storage observer that raises its resource exhaustion
error below the global configuration's ``fast_fail.disk_space_threshold_gb``
of free disk, a threshold the observer holds before it is registered with
the event manager; the observer already registered for a storage path takes
the threshold too, and without a global configuration the observer keeps its
own threshold. On a low disk each event is still stored (or answered) before
the error is raised, and the disk is checked again only after the check
interval, so the event manager logs the error once per interval; when storing
the event raises, that error propagates and the observer logs the disk error,
which it does not keep once raised. The first event is checked too, a free
space that cannot be read is a warning and loses no event, and a warning comes
before the error, below the larger of 1.0 GB and twice the threshold. The
observer hands its last low reading over once, as a new error. A named
observer that replaces one of the same name is registered only after the one
it replaces is unregistered, and a failed unregister leaves the name on the
old observer. The package conftest resets the EventManager and the observer
factory after each test.
"""

import gc
import logging
import weakref
from collections import namedtuple
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.experiment.events import ExperimentFinishedEarlyEvent
from panther.core.events.test.events import TestCompletedEvent
from panther.core.exceptions.fast_fail import ResourceExhaustionException
from panther.core.observer.factory import create_storage, get_observer_factory
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.observer.management.event_manager import EventManager

DiskUsage = namedtuple("DiskUsage", "total used free")
ONE_GB_FREE = DiskUsage(total=10 * 1024**3, used=9 * 1024**3, free=1024**3)
FIVE_GB_FREE = DiskUsage(total=10 * 1024**3, used=5 * 1024**3, free=5 * 1024**3)


class _LineRecorder(logging.Handler):
    """Keep the level and message of every line a logger writes."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelno, record.getMessage()))


@pytest.fixture(autouse=True)
def no_observer_left(no_handler_left):
    """Start from an empty registry; leave it empty and no handler under tmp_path."""
    StorageObserver.clear_instances()
    EventManager.reset_instance()
    yield
    StorageObserver.clear_instances()


def _storage_observer(storage_path, threshold):
    """Build a test's storage observer from a config with ``threshold``."""
    config = GlobalConfig()
    config.fast_fail.disk_space_threshold_gb = threshold
    return create_storage(global_config=config, output_dir=str(storage_path))


def _completed_test(number):
    """Return the completed event of the test numbered ``number``."""
    return TestCompletedEvent(test_id=f"t{number}", test_name=f"probe test {number}")


def _stored_completed_lines(root):
    """Count the test.completed lines in the .jsonl files under root."""
    return sum(
        1
        for path in root.rglob("*.jsonl")
        for line in path.read_text(encoding="utf-8").split("\n")
        if "test.completed" in line
    )


def _notify_two_completed_tests(tmp_path, disk_usage):
    """Send two completed tests through the event manager within one check interval.

    Args:
        tmp_path: The storage path of the observer.
        disk_usage: What shutil.disk_usage reports while the events are sent.

    Returns:
        The levels and messages the event manager logged.
    """
    observer = _storage_observer(tmp_path, 2.0)
    manager = EventManager.get_instance()
    manager.register_observer(observer)
    recorder = _LineRecorder()
    manager.logger.addHandler(recorder)
    observer.last_disk_check = 0
    try:
        with patch("shutil.disk_usage", return_value=disk_usage):
            manager.notify(_completed_test(1))
            manager.notify(_completed_test(2))
    finally:
        manager.logger.removeHandler(recorder)
    return recorder.lines


def test_the_storage_observer_raises_below_the_configured_free_space(tmp_path):
    observer = _storage_observer(tmp_path, 2.0)
    assert observer.disk_critical_threshold == 2.0

    observer.last_disk_check = 0
    with patch("shutil.disk_usage", return_value=ONE_GB_FREE):
        with pytest.raises(ResourceExhaustionException):
            observer.on_event(SimpleNamespace(data={}))


def test_on_a_low_disk_every_event_is_stored_and_the_error_logged_once(tmp_path):
    """Both events are stored; the second, inside the interval, is not checked."""
    lines = _notify_two_completed_tests(tmp_path, ONE_GB_FREE)

    assert _stored_completed_lines(tmp_path) == 2
    errors = [message for level, message in lines if level >= logging.ERROR]
    assert len(errors) == 1
    assert "1.00GB disk space remaining" in errors[0]
    # The event reached the observer and was stored: the line says it raised
    assert errors[0].startswith(
        "Observer 'StorageObserver' raised while handling event 'test.completed': "
    )


def test_a_check_request_on_a_low_disk_is_answered_then_raises(tmp_path):
    """The check is answered before the low disk is raised, once per interval."""
    observer = _storage_observer(tmp_path, 2.0)
    request = ExperimentFinishedEarlyEvent(experiment_id="probe", reason="probe")
    request.data["action"] = "check"
    recorder = _LineRecorder()
    observer.logger.addHandler(recorder)
    level = observer.logger.level
    observer.logger.setLevel(logging.DEBUG)

    observer.last_disk_check = 0
    try:
        with patch("shutil.disk_usage", return_value=ONE_GB_FREE):
            with pytest.raises(ResourceExhaustionException):
                observer.on_event(request)
            answered_before_the_raise = [
                message
                for _, message in recorder.lines
                if message.startswith("Check request for ExperimentFinishedEarlyEvent")
            ]
            assert observer.on_event(request) is False
    finally:
        observer.logger.setLevel(level)
        observer.logger.removeHandler(recorder)

    assert len(answered_before_the_raise) == 1


def test_when_storing_an_event_raises_on_a_low_disk_the_disk_error_is_logged(
    tmp_path,
):
    """The store's error propagates and the disk error is logged, not lost."""
    observer = _storage_observer(tmp_path, 2.0)
    unknown_result = SimpleNamespace(
        name="test.probe_result", data={"test_name": "probe", "result": True}
    )
    recorder = _LineRecorder()
    observer.logger.addHandler(recorder)

    observer.last_disk_check = 0
    try:
        with patch("shutil.disk_usage", return_value=ONE_GB_FREE):
            with patch.object(
                observer.results_manager,
                "on_event",
                side_effect=OSError(28, "No space left on device"),
            ):
                with pytest.raises(OSError, match="No space left on device"):
                    observer.on_event(unknown_result)
    finally:
        observer.logger.removeHandler(recorder)

    errors = [message for level, message in recorder.lines if level >= logging.ERROR]
    assert len(errors) == 1
    assert "1.00GB disk space remaining" in errors[0]


def test_a_raised_disk_error_is_freed_once_the_caller_drops_it(tmp_path):
    """The observer keeps no reference to the error, so it holds no frame alive."""
    observer = _storage_observer(tmp_path, 2.0)

    observer.last_disk_check = 0
    gc.disable()
    try:
        with patch("shutil.disk_usage", return_value=ONE_GB_FREE):
            with pytest.raises(ResourceExhaustionException) as raised:
                observer.on_event(SimpleNamespace(data={}))
        disk_error = weakref.ref(raised.value)
        del raised
        assert disk_error() is None
    finally:
        gc.enable()


def test_the_first_event_of_a_new_observer_is_checked(tmp_path):
    """A test shorter than the check interval has its disk checked once too."""
    observer = _storage_observer(tmp_path, 2.0)

    with patch("shutil.disk_usage", return_value=ONE_GB_FREE) as disk_usage:
        with pytest.raises(ResourceExhaustionException):
            observer.on_event(_completed_test(1))
        observer.on_event(_completed_test(2))

    disk_usage.assert_called_once_with(str(tmp_path))


def _observer_lines(observer, disk_usage, *events):
    """Send events to an observer under a disk_usage patch.

    Args:
        observer: The storage observer.
        disk_usage: The keyword arguments of the shutil.disk_usage patch.
        *events: The events to send.

    Returns:
        The levels and messages the observer logged, and the disk_usage mock.
    """
    recorder = _LineRecorder()
    observer.logger.addHandler(recorder)
    observer.last_disk_check = 0
    try:
        with patch("shutil.disk_usage", **disk_usage) as patched:
            for event in events:
                observer.on_event(event)
    finally:
        observer.logger.removeHandler(recorder)
    return recorder.lines, patched


def test_a_free_space_that_cannot_be_read_warns_once_and_loses_no_event(tmp_path):
    """Both events are stored; the failed check counts for the interval."""
    observer = _storage_observer(tmp_path, 2.0)

    lines, disk_usage = _observer_lines(
        observer,
        {"side_effect": FileNotFoundError(2, "No such file or directory")},
        _completed_test(1),
        _completed_test(2),
    )

    assert disk_usage.call_count == 1
    assert _stored_completed_lines(tmp_path) == 2
    above_info = [line for line in lines if line[0] > logging.INFO]
    assert [level for level, _ in above_info] == [logging.WARNING]
    assert str(tmp_path) in above_info[0][1]
    assert "No such file or directory" in above_info[0][1]
    assert observer.take_low_disk_reading() is None


@pytest.mark.parametrize(
    ("threshold", "free_gb", "warns"),
    [
        (2.0, 2.0, True),
        (2.0, 3.9, True),
        (2.0, 4.1, False),
        (0.25, 0.9, True),
        (0.25, 1.1, False),
    ],
    ids=["at-limit", "twice-below", "twice-above", "one-gb-below", "one-gb-above"],
)
def test_the_warning_comes_below_twice_the_threshold_and_never_under_one_gb(
    tmp_path, threshold, free_gb, warns
):
    """A free space equal to the threshold is not below it: a warning only."""
    observer = _storage_observer(tmp_path, threshold)
    free = int(free_gb * 1024**3)
    usage = DiskUsage(total=10 * 1024**3, used=10 * 1024**3 - free, free=free)

    lines, _ = _observer_lines(observer, {"return_value": usage}, _completed_test(1))

    warnings = [message for level, message in lines if level >= logging.WARNING]
    expected = [f"Low disk space warning: {free_gb:.2f}GB remaining"] if warns else []
    assert warnings == expected


def test_a_low_reading_is_handed_over_once_as_a_new_error(tmp_path):
    """A later good reading does not clear it; asking for it does."""
    observer = _storage_observer(tmp_path, 2.0)
    with patch("shutil.disk_usage", return_value=ONE_GB_FREE):
        with pytest.raises(ResourceExhaustionException) as raised:
            observer.on_event(_completed_test(1))
    observer.last_disk_check = 0
    with patch("shutil.disk_usage", return_value=FIVE_GB_FREE) as disk_usage:
        observer.on_event(_completed_test(2))
    assert disk_usage.call_count == 1

    error = observer.take_low_disk_reading()

    assert isinstance(error, ResourceExhaustionException)
    assert error is not raised.value
    assert str(error) == str(raised.value)
    assert error.context == raised.value.context
    assert error.context["available"] == 1.0
    assert error.context["required"] == 2.0
    assert error.__traceback__ is None
    assert observer.take_low_disk_reading() is None


def test_a_handed_over_reading_names_the_threshold_it_fell_below(tmp_path):
    """The threshold may change between the reading and the hand-over."""
    observer = _storage_observer(tmp_path, 2.0)
    with patch("shutil.disk_usage", return_value=ONE_GB_FREE):
        with pytest.raises(ResourceExhaustionException) as raised:
            observer.on_event(_completed_test(1))
    observer.disk_critical_threshold = 0.5

    error = observer.take_low_disk_reading()

    assert str(error) == str(raised.value)
    assert error.context == raised.value.context


def test_of_two_low_readings_the_last_one_is_handed_over(tmp_path):
    observer = _storage_observer(tmp_path, 2.0)
    half = DiskUsage(total=10 * 1024**3, used=19 * 1024**3 // 2, free=1024**3 // 2)
    for number, usage in enumerate((ONE_GB_FREE, half), start=1):
        observer.last_disk_check = 0
        with patch("shutil.disk_usage", return_value=usage):
            with pytest.raises(ResourceExhaustionException):
                observer.on_event(_completed_test(number))

    error = observer.take_low_disk_reading()

    assert str(error) == (
        "Critical: Only 0.50GB disk space remaining, "
        "below fast_fail.disk_space_threshold_gb (2.0)"
    )
    assert observer.take_low_disk_reading() is None


def test_with_enough_free_disk_every_event_is_stored_with_no_error(tmp_path):
    lines = _notify_two_completed_tests(tmp_path, FIVE_GB_FREE)

    assert _stored_completed_lines(tmp_path) == 2
    assert [message for level, message in lines if level >= logging.ERROR] == []


def test_the_observer_is_registered_with_the_configured_threshold(tmp_path):
    """The event manager never sees the observer with its previous threshold."""
    thresholds_at_registration = []
    event_manager = MagicMock()
    event_manager.register_observer.side_effect = (
        lambda observer, *args, **kwargs: thresholds_at_registration.append(
            observer.disk_critical_threshold
        )
    )
    config = GlobalConfig()
    config.fast_fail.disk_space_threshold_gb = 2.0
    get_observer_factory(config).set_event_manager(event_manager)

    create_storage(global_config=config, output_dir=str(tmp_path), auto_register=True)

    assert thresholds_at_registration == [2.0]


def test_a_named_observer_is_registered_after_the_one_it_replaces_is_removed(
    tmp_path,
):
    event_manager = MagicMock()
    config = GlobalConfig()
    get_observer_factory(config).set_event_manager(event_manager)

    first = create_storage(
        name="storage",
        global_config=config,
        output_dir=str(tmp_path / "first"),
        auto_register=True,
    )
    second = create_storage(
        name="storage",
        global_config=config,
        output_dir=str(tmp_path / "second"),
        auto_register=True,
    )

    registrations = [
        call[0]
        for call in event_manager.mock_calls
        if call[0] in ("register_observer", "unregister_observer")
    ]
    assert registrations == [
        "register_observer",
        "unregister_observer",
        "register_observer",
    ]
    assert event_manager.unregister_observer.call_args.args[0] is first
    assert event_manager.register_observer.call_args.args[0] is second


def _registrations(event_manager):
    """Return (call name, observer) for each (un)registration, in order."""
    return [
        (call[0], call.args[0])
        for call in event_manager.mock_calls
        if call[0] in ("register_observer", "unregister_observer")
    ]


def test_create_observer_unregisters_the_observer_it_replaces_by_name(tmp_path):
    event_manager = MagicMock()
    factory = get_observer_factory(GlobalConfig())
    factory.set_event_manager(event_manager)

    first = factory.create_observer(
        "storage",
        name="storage",
        auto_register=True,
        storage_path=str(tmp_path / "first"),
    )
    second = factory.create_observer(
        "storage",
        name="storage",
        auto_register=True,
        storage_path=str(tmp_path / "second"),
    )

    registrations = _registrations(event_manager)
    assert [name for name, _ in registrations] == [
        "register_observer",
        "unregister_observer",
        "register_observer",
    ]
    assert all(
        observer is expected
        for (_, observer), expected in zip(registrations, (first, first, second))
    )


def test_a_failed_unregister_leaves_the_name_on_the_observer_it_would_replace(
    tmp_path,
):
    event_manager = MagicMock()
    event_manager.unregister_observer.side_effect = RuntimeError("unregister failed")
    factory = get_observer_factory(GlobalConfig())
    factory.set_event_manager(event_manager)
    first = factory.create_observer(
        "storage",
        name="storage",
        auto_register=True,
        storage_path=str(tmp_path / "first"),
    )

    with pytest.raises(RuntimeError, match="unregister failed"):
        factory.create_observer(
            "storage",
            name="storage",
            auto_register=True,
            storage_path=str(tmp_path / "second"),
        )

    assert factory.get_observer("storage") is first
    assert [name for name, _ in _registrations(event_manager)] == [
        "register_observer",
        "unregister_observer",
    ]


def test_the_observer_registered_for_a_path_takes_the_new_threshold(tmp_path):
    first = _storage_observer(tmp_path, 2.0)

    second = _storage_observer(tmp_path, 0.25)

    assert second is first
    assert second.disk_critical_threshold == 0.25


def test_the_observer_registered_for_a_path_starts_without_a_low_reading(tmp_path):
    """Two managers can share a folder, and the first may never be cleaned up."""
    first = _storage_observer(tmp_path, 2.0)
    with patch("shutil.disk_usage", return_value=ONE_GB_FREE):
        with pytest.raises(ResourceExhaustionException):
            first.on_event(_completed_test(1))

    second = _storage_observer(tmp_path, 0.5)

    assert second is first
    assert second.take_low_disk_reading() is None
    with patch("shutil.disk_usage", return_value=FIVE_GB_FREE) as disk_usage:
        second.on_event(_completed_test(2))
    assert disk_usage.call_count == 1


def test_without_a_global_configuration_the_observer_keeps_its_threshold(tmp_path):
    observer = create_storage(output_dir=str(tmp_path))

    assert observer.disk_critical_threshold == 0.5
